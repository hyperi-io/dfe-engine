#  Project:      dfe-engine
#  File:         auth/bootstrap.py
#  Purpose:      Bootstrap auth stores with default groups, accounts, and roles
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Bootstrap auth stores for local authentication.

Creates the required directory structure, seeds default groups and the local
accounts, and copies the built-in roles.yaml if missing.

Two accounts are seeded from injected config, through ONE reconcile path:

``admin``      the everyday local admin. Its password comes from the deployment's
               secret store (``DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD``) and is issued with
               a forced change: the admin must replace it at first login, in every
               posture. Until then it is reasserted on every boot. After that it is
               issued again only when the injected value is neither the owner's
               password nor the one last issued (a rotation in the secret store).
               With ``DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD_MANAGED`` the operator chose
               the password and keeps it, so it is reconciled as a named seed is: no
               forced change, and config wins whenever the stored hash does not verify.
``breakglass`` the recovery admin, seeded from a hash committed in the deploy
               repo (:mod:`dfe_engine.auth.breakglass`).

The bootstrap admin is kept by default. An operator whose policy says otherwise
can retire it once the deployment has an admin of its own
(:mod:`dfe_engine.auth.admin_retirement`): the seed is skipped, the account stays
disabled, and the injected password may be deleted from the secret store.

Usage::

    from pathlib import Path
    from dfe_engine.auth.bootstrap import bootstrap_auth

    stores = bootstrap_auth(Path("/etc/dfe/auth"))
    account_store, group_store, api_key_store, role_config = stores
"""

import importlib.resources
import shutil
from datetime import UTC, datetime
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING

from scalo.logger import logger

from dfe_engine.auth.accounts import (
    Account,
    AccountFileError,
    AccountStore,
    matches_digest,
    refuse_unhashable_password,
)
from dfe_engine.auth.api_keys import APIKeyStore
from dfe_engine.auth.groups import (
    GroupExistsError,
    GroupMetrics,
    GroupStore,
    warn_identifier_collisions,
)
from dfe_engine.auth.role_store import RoleStore
from dfe_engine.auth.roles import RoleConfig
from dfe_engine.delete_marks import ClearSaved, SavedObjectsLeftError
from dfe_engine.settings import is_dev_posture

if TYPE_CHECKING:
    from dfe_engine.gitcrud.engine import GitCrud
    from dfe_engine.settings import SeedAccount

# Default local admin username
_DEFAULT_ADMIN_NAME = "admin"
# The shipped placeholder password. Refused outside a dev posture.
_DEFAULT_PASSWORD = "changeme"  # noqa: S105, RUF100 - dev placeholder
# Floor for any password the operator sets through the API.
MIN_ADMIN_PASSWORD_LENGTH = 12
# Group the local admin belongs to.
_ADMIN_GROUP = "dfe-admins"
# Email domain of a seeded account that has no address of its own.
_FALLBACK_EMAIL_DOMAIN = "dfe.local"


class DefaultCredentialsError(RuntimeError):
    """A configured password the engine will not start on.

    The admin password unset or the shipped default in a production posture, or an
    admin or seed account password longer than bcrypt hashes.
    """


def admin_account_name(override: str = "") -> str:
    """Local admin username: override, else ``admin``."""
    if override and override != _DEFAULT_ADMIN_NAME:
        return override
    return _DEFAULT_ADMIN_NAME


def seeded_account_email(username: str, recovery_email: str = "") -> str:
    """Contact email for a bootstrap-seeded local account.

    ``DFE_ENGINE_RECOVERY_EMAIL`` wins when set. Otherwise ``{username}@dfe.local``.
    """
    if recovery_email.strip():
        return recovery_email.strip()
    return f"{username}@{_FALLBACK_EMAIL_DOMAIN}"


def _is_synthetic_fallback_email(email: str, username: str) -> bool:
    """True when *email* is the placeholder ``{username}@dfe.local``."""
    return email == f"{username}@{_FALLBACK_EMAIL_DOMAIN}"


def admin_account_password(override: str = "") -> str:
    """Local admin password: override, else ``changeme``."""
    if override and override != _DEFAULT_PASSWORD:
        return override
    return _DEFAULT_PASSWORD


def default_credentials_in_use(admin_password: str) -> bool:
    r"""True when the deployment is running on the unset/shipped admin password.

    THE contract for the ``changeme`` check, and the one every repo in the suite
    copies: strip surrounding whitespace, then compare against empty and
    ``changeme``. The strip is what the copies disagree on -- a password arriving
    through a kubernetes Secret, a heredoc or an ``.env`` line keeps its trailing
    newline, so an exact comparison reads ``"changeme\n"`` as a minted password
    while the login it guards still accepts ``changeme``.
    """
    candidate = admin_password.strip()
    return not candidate or candidate == _DEFAULT_PASSWORD


def admin_on_default_password(
    account_store: AccountStore | None,
    admin_name: str,
    admin_password: str,
    *,
    held: bool = False,
) -> bool:
    """Whether the local admin still logs in on the shipped default password, now.

    THE ``default_credentials`` verdict, read fresh wherever it is reported. The
    configured password is what the boot reconcile issues, so it decides until the
    account shows otherwise: an admin that cannot hold a session (retired), or one
    whose owner has replaced its issued password, is off the default whatever
    config still says -- the reconcile does not issue that config value again. Both
    are fields the password-change path writes, so this is a store read, no bcrypt.
    A store with no admin has a retired one, or one that waits for the deploy repo.

    Args:
        account_store: The live account store. None while bootstrap is in flight.
        admin_name: The local admin's username.
        admin_password: The configured admin password.
        held: The admin can't sign in until the deploy repo is cloned
            (:func:`~dfe_engine.auth.admin_retirement.sign_in_held`).

    Returns:
        True while the default opens the admin account.
    """
    if held or not default_credentials_in_use(admin_password):
        return False
    if account_store is None:
        return True
    try:
        account = account_store.get(admin_name)
    except Exception as exc:
        # setup-status answers before login, and a record that doesn't load can't sign in.
        logger.warning("The local admin's record doesn't load", error=type(exc).__name__)
        return False
    if account is None or account.session_denied() is not None:
        return False
    # Never issued a password, so the next boot issues config's.
    if not account.seeded_password_hash:
        return True
    return account.password_change_required


def require_admin_password(admin_password: str, environment: str, *, retired: bool = False) -> None:
    """Refuse to start on the default admin password outside a dev posture.

    The posture predicate is the one gitops auto-merge gates on
    (:func:`dfe_engine.settings.is_dev_posture`), so a deployment cannot be dev
    enough to auto-merge yet production enough to be refused here, or the reverse.

    ``retired`` lifts the refusal: a retired admin is never seeded, so an absent
    password is the intended end state and the operator has deleted it.

    A dev posture on the default starts with a warning. Whether the admin is still
    on it is :func:`admin_on_default_password`, read where it is reported.

    Raises:
        DefaultCredentialsError: production posture with no minted password.
    """
    if retired or not default_credentials_in_use(admin_password):
        return
    if is_dev_posture(environment):
        logger.warning(
            f"Local admin is running on the default password '{_DEFAULT_PASSWORD}' "
            f"(DFE_ENGINE_ENV={environment}); change it before this deployment carries data"
        )
        return
    raise DefaultCredentialsError(
        f"DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD is unset or '{_DEFAULT_PASSWORD}' but "
        f"DFE_ENGINE_ENV is '{environment}': set DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD to the "
        "password your deployment minted (dfe-docker: make init; kubernetes: the "
        "engine Secret), or set DFE_ENGINE_ENV to dev/development/local/test/ci"
    )


def require_hashable_passwords(admin_password: str, seed_accounts: list[SeedAccount]) -> None:
    """Refuse to start on a configured password bcrypt cannot hash.

    The boot reconcile hashes the admin password and every seed account's, and bcrypt
    refuses more than 72 bytes, so a longer one would stop the reconcile partway
    without saying which setting caused it.

    Raises:
        DefaultCredentialsError: a configured password over the limit, naming its setting
            and never its value.
    """
    configured = [("DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD", admin_password)]
    configured += [
        (f"auth.local.seed_accounts[{seed.username}].password", seed.password)
        for seed in seed_accounts
    ]
    for setting, password in configured:
        try:
            refuse_unhashable_password(password)
        except ValueError as exc:
            raise DefaultCredentialsError(
                f"{setting} must be {exc}: the boot reconcile hashes it, so a longer one "
                "can never be issued; set a shorter one"
            ) from None


# Default group definitions: name -> (roles, description)
_DEFAULT_GROUPS: dict[str, tuple[list[str], str]] = {
    "dfe-admins": (["admin"], "Full administrative access"),
    "dfe-analysts": (["data_analyst"], "Hunt, query, source CRUD"),
    "dfe-viewers": (["data_viewer"], "Dashboard and query access"),
    "dfe-infra": (["infra_admin"], "Service and deployment management"),
    "dfe-ingest": (["ingest_admin"], "Ingest credentials and source edits for machine feeds"),
}


def bootstrap_auth(
    auth_dir: Path,
    default_admin_password: str = "",
    default_admin_name: str = "",
    admin_password_managed: bool = False,
    group_metrics: GroupMetrics | None = None,
    gitcrud: GitCrud | None = None,
    seed_accounts: list[SeedAccount] | None = None,
    breakglass_password: str = "",
    recovery_email: str = "",
    admin_held: bool = False,
    clear_saved: ClearSaved | None = None,
) -> tuple[
    AccountStore,
    GroupStore,
    APIKeyStore,
    RoleStore,
    RoleConfig,
]:
    """Bootstrap auth stores with sensible defaults.

    Creates subdirectories, seeds roles and groups, reconciles the local accounts
    from config, and returns the initialised stores.

    Args:
        auth_dir: Root directory for auth config files.
        default_admin_password: Password for the local admin. Empty falls through
            to ``changeme``.
        default_admin_name: Username for the local admin. Empty falls through
            to ``admin``.
        admin_password_managed: The operator chose the admin password and keeps it,
            so it is never issued with a forced change and config wins on every boot.
        group_metrics: Where the group store counts the group files it skips.
        gitcrud: When gitops is enabled, the deploy-repo engine. The live store is
            hydrated from it before the reconcile, an admin the reconcile created or
            re-hashed is persisted back into it, and the break-glass hash and the
            admin-retirement fact are read from its governance settings.
        seed_accounts: Named accounts reconciled on every boot (config wins), so
            shared team logins survive a teardown+rebuild unchanged (dfe-infra #106).
        breakglass_password: First-boot break-glass password. Minted into the
            deploy repo as a hash when none is committed, ignored thereafter.
        recovery_email: Contact email for the admin and break-glass accounts
            (``DFE_ENGINE_RECOVERY_EMAIL``). Empty falls back to ``{username}@dfe.local``.
        admin_held: The deploy repo can't say whether the admin is retired
            (:func:`~dfe_engine.auth.admin_retirement.sign_in_held`), so the admin is neither
            created, restored nor changed. Every other account is restored.
        clear_saved: Clears a deleted group's or account's saved objects.

    Returns:
        Tuple of (AccountStore, GroupStore, APIKeyStore, RoleStore, RoleConfig).

    Raises:
        ValueError: A configured seed account has a recovery account's name in another
            letter case, or names the break-glass account.
    """
    from dfe_engine.auth import account_durability

    accounts_dir = auth_dir / "accounts"
    groups_dir = auth_dir / "groups"
    api_keys_dir = auth_dir / "api-keys"
    rbac_dir = auth_dir.parent / "rbac"

    # Ensure directories exist
    for d in (accounts_dir, groups_dir, api_keys_dir, rbac_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Seed roles.yaml from the package when missing, and on every boot bring the built-in roles back to the package's grants
    roles_path = rbac_dir / "roles.yaml"
    if not roles_path.exists():
        _seed_roles(roles_path)
        logger.info(f"Seeded built-in roles.yaml to {roles_path}")
    role_store = RoleStore(roles_path)
    role_config = _load_roles(role_store, roles_path)

    account_store = AccountStore(accounts_dir, admin_name=default_admin_name)
    account_store.clear_saved = clear_saved
    _refuse_misspelt_seeds(account_store, seed_accounts or [])
    group_store = GroupStore(groups_dir, admin_name=default_admin_name, metrics=group_metrics)
    group_store.clear_saved = clear_saved
    api_key_store = APIKeyStore(api_keys_dir)

    # Seed default groups if the store has none
    if not group_store.list():
        _seed_groups(group_store)
        logger.info("Seeded default groups")
    # The writes refuse a new collision. One already stored is reported, not repaired.
    warn_identifier_collisions(groups=group_store.list())

    # Restore accounts from the durable deploy repo BEFORE the reconcile, so an
    # account the engine persisted survives a rebuild of the live store.
    read_heads = None
    if gitcrud is not None:
        read_heads = cache(partial(gitcrud.repo.branch_heads, bound="read"))
    admin_name = admin_account_name(default_admin_name)
    restored = account_durability.hydrate_from_deploy_repo(
        gitcrud, account_store, read_heads, leave=admin_name if admin_held else ""
    )
    if restored:
        logger.info(f"Restored {restored} account(s) from the deploy repo")

    from dfe_engine.auth import admin_retirement
    from dfe_engine.settings import SeedAccount

    # One reconcile path for every config-owned account: the admin goes through the
    # same mechanism as the named seeds, so a rebuild restores the minted credential.
    left_alone = admin_held or not _loads(account_store, admin_name)
    config_wins = admin_password_managed or (
        not left_alone and account_store.get(admin_name) is not None
    )
    retired = not left_alone and admin_retirement.is_retired(gitcrud)
    specs = [
        seed
        for seed in (seed_accounts or [])
        if seed.username != admin_name and _loads(account_store, seed.username)
    ]
    blocking = None if retired or left_alone else _account_blocking(account_store, admin_name)
    if blocking is not None:
        # A stopped start would leave no way in to delete the account.
        logger.error(
            f"Local admin '{admin_name}' was not created: an account has its name in another "
            "letter case, so delete that account and restart",
            account=blocking,
        )
    if not (retired or left_alone or blocking):
        specs.insert(
            0,
            SeedAccount(
                username=admin_name,
                password=admin_account_password(default_admin_password),
                groups=[_ADMIN_GROUP],
                email=seeded_account_email(admin_name, recovery_email),
            ),
        )
    issued = set() if admin_password_managed else {admin_name}
    seeded = _reconcile_seed_accounts(account_store, group_store, specs, issued=issued)

    if retired:
        _disable_retired_admin(account_store, admin_name)
    elif not left_alone:
        cleared = admin_password_managed and _clear_issued_password(account_store, admin_name)
        # Publish every boot that writes the admin's credential: an unpublished reset
        # leaves the superseded hash in the deploy repo for hydration to put back, and
        # the next boot resets it again.
        if admin_name in seeded or cleared:
            admin = account_store.get(admin_name)
            if admin is not None and account_durability.copy_loads(gitcrud, admin_name):
                account_durability.publish_direct(gitcrud, admin, summary="seed account")
            elif admin is not None and config_wins:
                account_store.unsettled.pop(admin_name, None)
                account_store.unpublished[admin_name] = admin.password_hash
            elif admin is not None:
                # The copy that doesn't load may hold the password its owner chose.
                account_store.unsettled[admin_name] = admin.password_hash

    # The recovery admin: its hash lives in the deploy repo, not in config.
    from dfe_engine.auth import breakglass

    breakglass.seed(
        account_store,
        group_store,
        gitcrud,
        breakglass_password,
        recovery_email=recovery_email,
        read_heads=read_heads,
    )

    return account_store, group_store, api_key_store, role_store, role_config


def _load_roles(role_store: RoleStore, path: Path) -> RoleConfig:
    """The stored roles with the built-in ones brought up to date, or the built-in ones alone when the file doesn't load.

    Such a file is left as it is, so its custom roles grant nothing until it is fixed.
    """
    builtin = RoleConfig.load_builtin()
    try:
        config = role_store.load_config()
    except Exception as exc:
        logger.error(
            "The stored roles do not load, so only the built-in ones grant anything",
            file=str(path),
            error=type(exc).__name__,
        )
        return builtin
    try:
        reapplied = role_store.reapply_builtins()
    except Exception as exc:
        logger.error(
            "The stored built-in roles could not be brought up to date, so the package's are "
            "used and the next start tries again",
            file=str(path),
            error=type(exc).__name__,
        )
        return RoleConfig({**config.roles, **builtin.roles})
    if reapplied:
        logger.info(f"Re-applied built-in roles from the package: {', '.join(reapplied)}")
        config = role_store.load_config()
    return config


def _loads(account_store: AccountStore, username: str) -> bool:
    """Whether *username*'s account file loads or there is none, with a log line for one that doesn't."""
    try:
        account_store.get(username)
    except AccountFileError as exc:
        logger.error(
            "Left an account file that does not load as it is, so its account can't sign in",
            account=username,
            error=exc.kind,
        )
        return False
    return True


def _refuse_misspelt_seeds(account_store: AccountStore, seed_accounts: list[SeedAccount]) -> None:
    from dfe_engine.auth.breakglass import USERNAME as BREAKGLASS_USERNAME

    for spec in seed_accounts:
        # Its password is the hash in the deploy repo, never one config holds.
        if spec.username == BREAKGLASS_USERNAME:
            raise ValueError(
                f"auth.local.seed_accounts names '{BREAKGLASS_USERNAME}', the break-glass "
                "account: remove it"
            )
        name = account_store.protected.matching(spec.username)
        if name not in (None, spec.username):
            raise ValueError(
                f"auth.local.seed_accounts has '{spec.username}', the recovery account '{name}' in "
                "another letter case: rename or remove it"
            )


def _account_blocking(account_store: AccountStore, admin_name: str) -> str | None:
    """The stored account that keeps *admin_name* from being created, its name in another letter case."""
    if account_store.get(admin_name) is not None:
        return None
    stored = account_store.stored_name(admin_name)
    return None if stored == admin_name else stored


def _disable_retired_admin(
    account_store: AccountStore,
    admin_name: str,
) -> None:
    """Keep a retired admin disabled, whatever the deploy repo's copy of it says.

    The retirement fact is the authority: an account doc restored from a commit
    made before the retirement is still enabled, and this is what stops that
    rebuild handing the credential back.
    """
    account = account_store.get(admin_name)
    if account is not None and account.enabled:
        # The retirement fact in the deploy repo is what authorises disabling a
        # protected name. The store refuses it from anywhere else.
        account_store.update(admin_name, enabled=False, allow_protected=True)
        logger.info(f"Local admin '{admin_name}' is retired; disabled the account")


def _clear_issued_password(account_store: AccountStore, admin_name: str) -> bool:
    """Drop the forced change and the issued digest from a managed admin.

    The digest goes too, so turning the setting off again finds no issued password
    and issues config's with a forced change.

    Returns:
        True when the account was written.
    """
    account = account_store.get(admin_name)
    if account is None or not (account.password_change_required or account.seeded_password_hash):
        return False
    cleared = account.model_copy(
        update={
            "password_change_required": False,
            "seeded_password_hash": "",
            "updated_at": datetime.now(UTC).isoformat(),
        }
    )
    # Only the two issue fields change, so the protected-state floor has nothing to check.
    account_store.put(cleared, allow_protected=True)
    logger.info(
        f"Local admin '{admin_name}' password is operator-managed; cleared the forced change"
    )
    return True


def _seed_roles(dest: Path) -> None:
    """Copy built-in roles.yaml to dest."""
    pkg = importlib.resources.files("dfe_engine.auth.resources")
    resource = pkg.joinpath("roles.yaml")
    with importlib.resources.as_file(resource) as src:
        shutil.copy2(src, dest)


def _seed_groups(group_store: GroupStore) -> None:
    """Create default groups.

    One whose delete is unfinished, and can't be finished now, is created anyway: the engine
    can't start without it, and what the earlier group saved stays with the new one.
    """
    for name, (roles, description) in _DEFAULT_GROUPS.items():
        try:
            group_store.create(name, roles=roles, description=description)
        except SavedObjectsLeftError as exc:
            logger.warning(
                "default group created over saved objects an earlier one of its name left",
                group=name,
                error=str(exc.__cause__ or exc),
            )
            group_store.forget_delete(name)
            group_store.create(name, roles=roles, description=description)
        except GroupExistsError:
            logger.error("Left a default group's file that does not load as it is", group=name)


def _config_password_wins(
    account_store: AccountStore,
    account: Account,
    password: str,
    *,
    issued: bool,
) -> bool:
    """Whether the reconcile writes the configured *password* over the stored one.

    A named seed, and an issued password its owner has not yet replaced, follow
    config whenever the stored hash no longer verifies. An admin from before the
    flag was never issued its password, so config issues it. Once the owner has
    replaced an issued password, config wins only when it differs from both the
    owner's password and the one last issued -- a rotation in the secret store --
    so a restart keeps the owner's choice, including when the owner's password is
    written back into config.
    """
    if not issued or account.password_change_required:
        return not account_store.verify_password(account.username, password)
    if not account.seeded_password_hash:
        return True
    if account_store.verify_password(account.username, password):
        return False
    return not matches_digest(password, account.seeded_password_hash)


def _is_floor(account_store: AccountStore, username: str, group: str) -> bool:
    """Whether *username* is a recovery account and *group* the one it may not be without."""
    protected = account_store.protected
    return group == protected.group and protected.is_protected(username)


def _reconcile_seed_accounts(
    account_store: AccountStore,
    group_store: GroupStore,
    seed_accounts: list[SeedAccount],
    *,
    issued: set[str] | None = None,
) -> list[str]:
    """Create or reconcile config-owned accounts so config wins on every boot.

    For each spec: create it if absent, else reset the password when config wins
    (:func:`_config_password_wins`) and align its groups to the config. Group
    rosters are reconciled to match exactly -- added to the config's groups,
    removed from any other.

    Args:
        account_store: The live account store.
        group_store: The live group store.
        seed_accounts: The config-owned accounts.
        issued: Usernames whose configured password is issued with a forced
            change -- the owner must replace it at first login.

    Returns:
        The usernames whose stored credential this pass wrote -- created or
        reset. The caller mirrors those into the deploy repo, so the durable copy
        tracks the hash the live store is actually serving.
    """
    issued = issued or set()
    # An account keeps a group whose file doesn't load, which grants nothing until it does.
    groups, unreadable = group_store.snapshot()
    known_groups = {group.name for group in groups} | unreadable
    seeded: list[str] = []

    for spec in seed_accounts:
        wanted_groups = []
        for gname in spec.groups:
            if gname in known_groups or _is_floor(account_store, spec.username, gname):
                wanted_groups.append(gname)
            else:
                logger.warning(
                    f"Seed account '{spec.username}' references unknown group '{gname}'; skipped"
                )

        change_required = spec.username in issued
        account = account_store.get(spec.username)
        if account is None:
            try:
                account_store.create(
                    spec.username,
                    spec.password,
                    groups=wanted_groups,
                    email=spec.email,
                    change_required=change_required,
                    allow_protected=account_store.protected.is_protected(spec.username),
                )
            except SavedObjectsLeftError as exc:
                logger.error(
                    "account not seeded: saved objects of a deleted account of its name are still "
                    "stored, so the next start seeds it",
                    username=spec.username,
                    error=str(exc.__cause__ or exc),
                )
                continue
            seeded.append(spec.username)
            logger.info(f"Seeded named account '{spec.username}'")
        else:
            if spec.password and _config_password_wins(
                account_store, account, spec.password, issued=change_required
            ):
                account_store.reset_password(
                    spec.username, spec.password, change_required=change_required
                )
                seeded.append(spec.username)
                logger.info(f"Reconciled password for seed account '{spec.username}'")
            updates: dict[str, object] = {}
            if set(account.groups) != set(wanted_groups):
                updates["groups"] = wanted_groups
            if spec.email and (
                not account.email
                or (
                    account.email != spec.email
                    and not _is_synthetic_fallback_email(spec.email, spec.username)
                )
            ):
                updates["email"] = spec.email
            if updates:
                account_store.update(spec.username, allow_protected=False, **updates)
                logger.info(f"Reconciled fields for seed account '{spec.username}'")

        # Reconcile the group rosters to match the account's groups exactly.
        wanted = set(wanted_groups)
        for group in group_store.list():
            if group.name in wanted:
                group_store.add_member(group.name, spec.username)
            elif spec.username in group.members:
                group_store.remove_member(group.name, spec.username)

    return seeded
