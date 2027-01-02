#  Project:      dfe-engine
#  File:         auth/admin_retirement.py
#  Purpose:      Retire the bootstrap admin: the deploy-repo fact and its precondition
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Retirement of the bootstrap admin, recorded in the deploy repo.

The deployment mints a random admin password and injects it as
``DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD``. The engine issues that credential with a forced
change at first login and reasserts it whenever the injected value changes
(``auth/bootstrap.py``). That is what makes a rebuild restore the account, and it
is also why the plaintext can never be deleted from the Secret or ``.env`` -- the
engine refuses to start without it, and anyone able to write it can issue
themselves the admin at the next boot.

Retirement ends that. The fact lives beside the break-glass hash in the deploy
repo (``governance/settings/auth.yaml``, key ``admin_retired``), so it survives a
rebuild the same way: with it set, boot skips the admin seed, the account stays
disabled, and the injected password may be deleted. The break-glass account is
the recovery path from then on.

Reversal is deliberately not an API. Remove ``admin_retired`` from
``governance/settings/auth.yaml`` in the deploy repo and restart. The account stays
disabled until another admin enables it, and where that change opens a review, until
the review merges.
"""

from typing import TYPE_CHECKING

from scalo.logger import logger

from dfe_engine.auth import auth_settings
from dfe_engine.auth.auth_settings import CLASS, NAME, AuthSettingsError
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from dfe_engine.auth.accounts import Account, AccountStore
    from dfe_engine.auth.groups import Group, GroupStore
    from dfe_engine.gitcrud.engine import GitCrud
    from dfe_engine.gitops.repo import PublishResult

KEY = "admin_retired"

# The role that makes an account able to run the deployment without the bootstrap
# admin. Group roles resolve to it (dfe-admins), never the account directly.
ADMIN_ROLE = "admin"


def is_retired(crud: GitCrud | None) -> bool:
    """Whether the bootstrap admin has been retired. False when no version of the settings loads.

    Without gitops there is no deploy repo to record the fact in, so no retirement.
    """
    if crud is None:
        return False
    try:
        return auth_settings.read(crud).admin_retired
    except AuthSettingsError as exc:
        logger.warning("The admin reads as not retired", error=str(exc))
        return False


def sign_in_held(crud: GitCrud | None) -> bool:
    """Whether the local admin waits for the deploy repo, as only the repo has its retirement.

    It waits while the repo isn't cloned, and while no version of the auth settings loads.
    """
    if crud is None:
        return False
    if not crud.repo.attached:
        return True
    try:
        auth_settings.read(crud)
    except AuthSettingsError:
        return True
    return False


def set_retired(crud: GitCrud, actor: str) -> PublishResult:
    """Commit the retirement fact. Direct, never routed through a review PR.

    A fact sitting on an unmerged branch would let the next boot seed the admin
    again, so the write that the caller reports as done has to be on main. It is
    conditional on the head it read, so it never writes an older auth.yaml over a
    peer's commit to it.

    Raises:
        AuthSettingsError: The settings file doesn't load.
    """
    auth_settings.check_writable(crud)
    message = build_message(
        CommitContext(ctype="rbac", scope=NAME, summary="retire the bootstrap admin", actor=actor)
    )
    return crud.retry_on_conflict(
        lambda: crud.set_key(
            CLASS, NAME, KEY, True, actor, message=message, base_revision=crud.head_revision()
        )
    )


def _system_admin_group_names(groups: list[Group]) -> set[str]:
    """Names of system-scope groups that carry the admin role."""
    from dfe_engine.auth.groups import GROUP_SCOPE_SYSTEM

    return {g.name for g in groups if ADMIN_ROLE in g.roles and g.scope == GROUP_SCOPE_SYSTEM}


def is_system_admin_group(name: str, groups: list[Group]) -> bool:
    """True when *name* is a system-scope group in *groups* that carries the admin role."""
    return name in _system_admin_group_names(groups)


def account_holds_system_admin(
    account: Account,
    groups: list[Group],
    *,
    bindings: Mapping[str, str],
) -> bool:
    """True when *account* holds a system-scope group that carries the admin role."""
    from dfe_engine.auth.membership import groups_held, groups_named

    admin_names = _system_admin_group_names(groups)
    if not admin_names:
        return False
    held = groups_named(groups_held(account, groups, bindings=bindings), groups)
    return any(group.name in admin_names for group in held)


def _usable_admin_session(account: Account) -> bool:
    """Whether *account* can sign in with roles (enabled, unblocked, past issued password).

    An account an IdP sign-in created must also be one a sign-in can still match.
    """
    from dfe_engine.auth.jit import JitProvisioner

    matched = (
        not account.external
        or bool(account.subject or account.identities)
        or JitProvisioner.external_id_reaches(account)
    )
    return matched and account.session_denied() is None and not account.password_change_required


def _keeps_deployment_running(account: Account) -> bool:
    """Whether *account* counts toward the last-admin floor: usable, and not ``breakglass``.

    The recovery credential never counts, or its existence alone would let an
    operator cut off every normal sign-in path.
    """
    from dfe_engine.auth.breakglass import USERNAME as BREAKGLASS_USERNAME

    return account.username != BREAKGLASS_USERNAME and _usable_admin_session(account)


def _admin_remains(
    accounts: Iterable[Account],
    groups: list[Group],
    *,
    bindings: Mapping[str, str],
    excluding: str = "",
) -> bool:
    """True when an account other than *excluding* counts toward the floor under *groups*."""
    if not _system_admin_group_names(groups):
        return False
    for account in accounts:
        if account.username == excluding or not _keeps_deployment_running(account):
            continue
        if account_holds_system_admin(account, groups, bindings=bindings):
            return True
    return False


def other_usable_admin_exists(
    account_store: AccountStore | None,
    group_store: GroupStore | None,
    *,
    bindings: Mapping[str, str],
    excluding: str,
) -> bool:
    """True when a usable system-admin account other than *excluding* and ``breakglass`` remains.

    The floor for deleting, deactivating or demoting an admin: someone other
    than the recovery credential can still run the deployment. The bootstrap
    admin counts while it can sign in, since until it is retired it is a normal
    sign-in path. An account whose file doesn't load can't sign in, so it never counts.
    """
    if account_store is None or group_store is None:
        return False
    accounts = account_store.scan()
    return _admin_remains(accounts, group_store.list(), bindings=bindings, excluding=excluding)


def locks_out_last_admin(
    account: Account,
    account_store: AccountStore | None,
    group_store: GroupStore | None,
    *,
    bindings: Mapping[str, str],
    enabled: bool | None = None,
    blocked: bool | None = None,
) -> bool:
    """True when disabling, blocking or deleting *account* would leave no usable system admin.

    A delete is asked as ``enabled=False``. No-op when the write does not lock
    the account out, when it already cannot hold a session, when it is
    ``breakglass``, or when it does not hold the system admin role.
    """
    if enabled is not False and blocked is not True:
        return False
    if account_store is None or group_store is None:
        return False
    if not _keeps_deployment_running(account):
        return False
    groups = group_store.list()
    if not account_holds_system_admin(account, groups, bindings=bindings):
        return False
    return not other_usable_admin_exists(
        account_store, group_store, bindings=bindings, excluding=account.username
    )


def locks_out_last_admin_by_group_loss(
    account: Account,
    account_store: AccountStore | None,
    group_store: GroupStore | None,
    *,
    bindings: Mapping[str, str],
    held_after: Collection[str],
) -> bool:
    """True when a membership write would leave no usable system admin.

    *held_after* is the group names the account would hold once the write lands
    (:func:`~dfe_engine.auth.membership.groups_held_after`). No-op when the
    account already cannot hold a session, is ``breakglass``, does not hold
    system admin now, or would still hold a system-scope admin group after the
    write.
    """
    if account_store is None or group_store is None:
        return False
    if not _keeps_deployment_running(account):
        return False
    groups = group_store.list()
    if not account_holds_system_admin(account, groups, bindings=bindings):
        return False
    admin_names = _system_admin_group_names(groups)
    if any(name in admin_names for name in held_after):
        return False
    return not other_usable_admin_exists(
        account_store, group_store, bindings=bindings, excluding=account.username
    )


def locks_out_last_admin_by_group_change(
    account_store: AccountStore | None,
    group_store: GroupStore | None,
    *,
    bindings: Mapping[str, str],
    group_name: str,
    after: Group | None,
) -> bool:
    """True when replacing *group_name* with *after* (None deletes it) leaves no usable system admin.

    Covers every way a group write demotes: members dropped, the admin role
    removed from its roles, or its IdP link moved off the logins that held it.
    Refuses only a write that takes the deployment from having such an admin to
    having none, so a deployment with none yet is not frozen.
    """
    if account_store is None or group_store is None:
        return False
    before = group_store.list()
    changed = [group for group in before if group.name != group_name]
    if after is not None:
        changed.append(after)
    accounts = list(account_store.scan())
    return _admin_remains(accounts, before, bindings=bindings) and not _admin_remains(
        accounts, changed, bindings=bindings
    )


def locks_out_last_admin_by_member_removals(
    account_store: AccountStore | None,
    group_store: GroupStore | None,
    *,
    bindings: Mapping[str, str],
    group_name: str,
    removed: Collection[str],
) -> bool:
    """True when dropping *removed* from *group_name* leaves no usable system admin.

    Simulates the whole removal set at once, so a single write that drops every
    remaining usable admin is refused even when each member alone would still
    leave another.
    """
    if not removed or account_store is None or group_store is None:
        return False
    group = group_store.get(group_name)
    if group is None:
        return False
    dropped = set(removed)
    after = group.model_copy(update={"members": [m for m in group.members if m not in dropped]})
    return locks_out_last_admin_by_group_change(
        account_store, group_store, bindings=bindings, group_name=group_name, after=after
    )


def another_admin_exists(
    account_store: AccountStore | None,
    group_store: GroupStore | None,
    admin_name: str,
    *,
    bindings: Mapping[str, str],
) -> bool:
    """True when an account other than the seeded pair can sign in holding the admin role.

    The precondition for retirement, and the hint setup-status reports -- one
    predicate, so the hint never offers what the API refuses. Neither
    the bootstrap admin nor ``breakglass`` counts: retiring onto the recovery
    credential is what this exists to avoid. Only a system-scope group counts --
    an org-scoped group's roles bind inside that org, so its members cannot run
    the deployment. The account must hold that group the way a session does
    (:func:`~dfe_engine.auth.membership.groups_held`, under *bindings*, the
    deployment's ``auth.source_provider_bindings``). It must also be enabled,
    unblocked and past any issued password, since until then its session holds
    no roles.
    """
    return other_usable_admin_exists(
        account_store, group_store, bindings=bindings, excluding=admin_name
    )
