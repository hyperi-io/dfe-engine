#  Project:      dfe-engine
#  File:         auth/breakglass.py
#  Purpose:      The break-glass recovery account and its hash in governance settings
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The break-glass account: an OIDC-bypassing recovery admin verified from gitcrud.

The everyday ``admin`` account is reconciled from injected config on every boot,
so it is only as durable as the secret store that injects it. ``breakglass`` is
the recovery credential for the case where that store, the IdP, or the engine's
own state is gone: its bcrypt hash is committed to the deploy repo's governance
settings (``governance/settings/auth.yaml``), which survives a total teardown of
the engine and the UI.

The plaintext is never stored. ``DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD`` is a mint-once
input: with no hash committed yet it is hashed and committed, and from then on it
is ignored, so leaving it in a compose file does not reassert an old password.
A password reset through the accounts API replaces the committed hash
(:func:`dfe_engine.auth.account_durability.publish_breakglass_hash`), which is
what keeps the new password through a restart.

``breakglass.enabled`` (default true) turns the account off once OIDC is verified.
A login with the right password against a disabled account is refused with a reason
rather than the generic invalid-credentials answer, because the caller is an operator
who needs to know the account was switched off. A wrong password gets the generic
answer, so the switch is never told to someone without the password.

With gitops disabled there is nowhere durable to hold the hash, so no break-glass
account is seeded at all -- the deployment has only ``admin``.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

from scalo.logger import logger

from dfe_engine.auth.accounts import Account, hash_password
from dfe_engine.auth.password_reviews import PasswordFile, password_at_start
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ResourceNotFoundError

if TYPE_CHECKING:
    from dfe_engine.auth.accounts import AccountStore
    from dfe_engine.auth.groups import GroupStore
    from dfe_engine.gitcrud.engine import GitCrud
    from dfe_engine.gitops.branch_history import BranchHeads

# The break-glass username is fixed: a deployment that has lost its UI recovers by
# typing a name the operator can be told once, in the docs.
USERNAME = "breakglass"
# Admin group, so the account resolves the admin role like any other member.
GROUP = "dfe-admins"

# Where the hash lives: the same governed settings class the auto-merge flag uses.
CLASS = "gov_settings"
NAME = "auth"
KEY_HASH = "breakglass.password_hash"
KEY_ENABLED = "breakglass.enabled"
PASSWORD_FILE = PasswordFile(CLASS, NAME, section="breakglass")


def _settings_doc(crud: GitCrud) -> dict:
    """The governance auth settings doc. Absent or unreadable reads as empty.

    Fail-soft on purpose: a hand-edited auth.yaml that no longer parses must not
    500 every login and every startup. An empty doc means no stored hash (no
    break-glass account) and the enabled default.
    """
    try:
        return crud.get(CLASS, NAME)
    except ResourceNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("break-glass settings file is unreadable", error=type(exc).__name__)
        return {}


def _settings_load(crud: GitCrud) -> bool:
    """Whether the auth settings file loads, or isn't there."""
    try:
        section = crud.get(CLASS, NAME).get("breakglass")
    except ResourceNotFoundError:
        return True
    except Exception:
        return False
    return section is None or isinstance(section, dict)


def _section(crud: GitCrud) -> dict:
    section = _settings_doc(crud).get("breakglass")
    return section if isinstance(section, dict) else {}


def _remote_hash(crud: GitCrud) -> str:
    """The hash the REMOTE deploy repo carries right now, or empty when it carries none.

    Fail-soft for the same reason :func:`_settings_doc` is: an unreachable remote must
    not stop a boot, and reading it as absent only costs a mint.
    """
    try:
        section = crud.get_remote(CLASS, NAME).get("breakglass")
    except Exception as exc:
        logger.warning("Could not read the break-glass hash from the remote", error=str(exc))
        return ""
    value = section.get("password_hash", "") if isinstance(section, dict) else ""
    return value if isinstance(value, str) else ""


def stored_hash(crud: GitCrud | None) -> str:
    """The committed bcrypt hash, or empty when there is none."""
    if crud is None:
        return ""
    value = _section(crud).get("password_hash", "")
    return value if isinstance(value, str) else ""


def published_hash(crud: GitCrud) -> str:
    """The hash on the deploy repo's main: the remote's where there is one, else this clone's."""
    return _remote_hash(crud) if crud.repo.has_remote else stored_hash(crud)


def is_enabled(crud: GitCrud | None) -> bool:
    """Whether the break-glass account may authenticate. Default and fallback: true.

    An unreadable or absent setting leaves the recovery path open -- the account
    still needs its password, and failing closed here would remove the very escape
    hatch this account exists to be.
    """
    if crud is None:
        return True
    return bool(_section(crud).get("enabled", True))


def set_enabled(crud: GitCrud, enabled: bool, actor: str) -> None:
    """Commit the enabled flag through the governed path (audited)."""
    message = build_message(
        CommitContext(
            ctype="rbac",
            scope=NAME,
            summary=f"break-glass {'enabled' if enabled else 'disabled'}",
            actor=actor,
        )
    )
    crud.set_key(CLASS, NAME, KEY_ENABLED, enabled, actor, message=message)


def mint_hash(crud: GitCrud, password: str, actor: str = "dfe-engine") -> str:
    """Commit a hash of *password* as the break-glass hash, unless one is already there.

    Replicas boot together and each reads its own clone, which on a first boot carries
    no hash yet, so the deploy repo is read before minting and after committing -- one
    deployment must end up with ONE break-glass credential, not one per replica.

    Returns:
        The hash the deploy repo holds for the account.
    """
    committed = _remote_hash(crud)
    if committed:
        return committed
    digest = hash_password(password)
    message = build_message(
        CommitContext(ctype="rbac", scope=NAME, summary="mint break-glass hash", actor=actor)
    )
    crud.set_key(CLASS, NAME, KEY_HASH, digest, actor, message=message)
    return _remote_hash(crud) or digest


def seed(
    account_store: AccountStore,
    group_store: GroupStore,
    crud: GitCrud | None,
    mint_password: str = "",
    recovery_email: str = "",
    read_heads: Callable[[], BranchHeads] | None = None,
) -> str:
    """Reconcile the break-glass account against the committed hash. Returns the hash it now has.

    Mints the hash first when none is committed and a first-boot password was
    configured. With no gitcrud and no committed hash there is nothing durable to
    seed from, so no account is created and an empty string comes back. A settings file
    that doesn't load mints nothing and leaves the account as it is. *read_heads* reads
    the deploy repo's branches, once for every account of a start.
    """
    if crud is None:
        return ""

    account = account_store.get(USERNAME)
    if not _settings_load(crud):
        logger.warning("Left the break-glass account as it is: its settings file does not load")
        if account is None:
            return ""
        account_store.unsettled[USERNAME] = account.password_hash
        return account.password_hash

    if read_heads is None:
        read_heads = partial(crud.repo.branch_heads, bound="read")
    digest = stored_hash(crud)
    if not digest and mint_password:
        digest = mint_hash(crud, mint_password)
        # A read from before the mint has no hash on main.
        read_heads = partial(crud.repo.branch_heads, bound="read")
        logger.info("Minted the break-glass password hash into the deploy repo")
    if not digest:
        return ""

    if account is not None and account.password_hash != digest:
        on_main = password_at_start(crud, PASSWORD_FILE, account, account_store, read_heads)
        digest = account.password_hash if on_main is None else on_main["password_hash"]
    from dfe_engine.auth.bootstrap import seeded_account_email

    wanted = seeded_account_email(USERNAME, recovery_email)
    if recovery_email.strip():
        email = wanted
    else:
        email = account.email if account and account.email else wanted
    if account is None or account.password_hash != digest:
        # enabled stays True on the account: the governance flag is the ONE switch.
        now = datetime.now(UTC).isoformat()
        account_store.put(
            Account(
                username=USERNAME,
                password_hash=digest,
                enabled=True,
                groups=[GROUP],
                email=email,
                created_at=account.created_at if account else now,
                updated_at=now,
                session_generation=account.session_generation if account else 0,
            )
        )
        if account is not None:
            # Main's hash back on the live account must not revive a token minted under it.
            account_store.end_sessions(USERNAME)
        logger.info("Reconciled the break-glass account from the deploy repo hash")
    elif account.email != email:
        account_store.update(USERNAME, email=email)
    group_store.add_member(GROUP, USERNAME)
    return digest
