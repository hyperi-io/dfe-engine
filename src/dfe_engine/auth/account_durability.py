#  Project:      dfe-engine
#  File:         auth/account_durability.py
#  Purpose:      Persist local-account changes into the deploy repo (survive rebuild)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Durability layer for local accounts: mirror the live store into the deploy repo.

The live ``AccountStore`` (``auth_dir/accounts``) is the auth source of truth and
takes effect immediately -- a password reset is live on the next login. That
directory is ephemeral on a container rebuild, so on its own the credential is
lost the moment the pod is recreated.

This module mirrors every change to the local admin into the deploy repo's
governed ``accounts`` class (``governance/rbac/accounts``), which is the durable
SSoT, and hydrates the live store back from it on boot. The ``breakglass``
account's password is held differently -- as one hash in the governance settings
(:mod:`dfe_engine.auth.breakglass`) -- so a new password for it is committed
there instead. Both go through the normal governed-write routing
(``gitcrud/routing.py``): a dev/solo deployment commits straight to main
(auto-merge), a production+team deployment opens a review PR -- or, when no forge
is configured, hands back the git commands to merge the branch.

When gitops is disabled (no deploy repo) the live store IS the durable store -- a
plain file share -- so there is nothing to mirror and ``git_merged`` is
true.

A session end skips that routing and goes straight to main on every posture
(:func:`publish_session_end`): it only takes access away, and the boot hydrate would
otherwise put the old one back. The hydrate also keeps the later of the two copies'
session ends.
"""

import shlex
from functools import cache, lru_cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from scalo.logger import logger

from dfe_engine.auth import breakglass, recovery_tokens
from dfe_engine.auth.accounts import Account, later_session_end
from dfe_engine.auth.password_reviews import (
    PASSWORD_STATE,
    PasswordFile,
    hash_at,
    note_unreadable,
    open_reviews,
    password_at_start,
    password_on_main,
    review_branches,
)
from dfe_engine.gitcrud.auto_merge import resolve_state
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import (
    ConcurrencyConflictError,
    ResourceNotFoundError,
    UnreadableResourceError,
)
from dfe_engine.gitcrud.forge import ForgeError
from dfe_engine.gitcrud.routing import (
    ReviewRequiredError,
    WriteOutcome,
    landed_on,
    pr_branch_name,
    route_write,
)
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.names import VALID_NAME

if TYPE_CHECKING:
    from collections.abc import Callable

    from dfe_engine.auth.accounts import AccountStore
    from dfe_engine.gitcrud.engine import GitCrud
    from dfe_engine.gitcrud.forge import ForgeProvider
    from dfe_engine.gitops.branch_history import BranchHeads
    from dfe_engine.gitops.repo import PublishResult

# The gitcrud resource class for accounts (registry.py). rbac_prefix "governance",
# so routing forces a review PR on production+team and a direct commit otherwise.
ACCOUNTS_CLASS = "accounts"
_RBAC_CLASS = "governance"

# The fields a session end writes onto the deploy repo's copy, only ever to take access away.
_SESSION_STATE = (
    "session_epoch",
    "session_generation",
    "enabled",
    "disabled_at",
    "blocked",
    "blocked_at",
)
# One read-and-write, then one more when another write lands between the two.
_SESSION_END_ATTEMPTS = 2


# -- Response / state models ----------------------------------


class AccountGitPending(BaseModel):
    """What the operator must do to make a not-yet-merged change durable."""

    pr_url: str | None = Field(
        default=None, description="Review PR to merge (production+team with a forge)."
    )
    command: str | None = Field(
        default=None,
        description="Git command to merge the review branch, when no forge is configured.",
    )
    branch: str | None = Field(default=None, description="The review branch the change is on.")


class AccountGitState(BaseModel):
    """Durability state of an account change, for the API + the setup wizard."""

    enabled: bool = Field(
        description="This account's password is kept in the deploy repo: the local admin "
        "and breakglass on a gitops deploy. False for a regular user -- durable in its "
        "own store, no git flow."
    )
    auto_merge: bool = Field(description="Effective auto-merge: changes commit straight to main.")
    committed: bool = Field(
        description="The change is committed into git -- a review branch/PR, or main. True as "
        "soon as the write lands, so a pending PR reads as saved (safe), not failed."
    )
    merged: bool = Field(
        description="The durable copy matches the live account -- on main, survives a rebuild. "
        "False while a review PR is committed but unmerged (committed stays true)."
    )
    pending: AccountGitPending | None = Field(
        default=None, description="Present when merged is false: the action to make it durable."
    )


# The git-disabled deployment: the live store is a plain file share, so it is
# already durable and there is nothing to merge. Also the state for a regular
# account, whose durability is its own YAML store, not git.
_FILE_SHARE_STATE = AccountGitState(
    enabled=False, auto_merge=False, committed=False, merged=True, pending=None
)


def not_git_backed_state() -> AccountGitState:
    """Durability state for an account that is not git-persisted (its store is durable)."""
    return _FILE_SHARE_STATE


def is_local_admin(username: str, admin_name: str) -> bool:
    """True for the local admin, the one account whose whole doc the deploy repo carries.

    Regular users and groups live in the YAML stores.
    ``breakglass`` is git-backed too, but only as a hash in the governance settings,
    so it is not this. ``admin_name`` is the configured name
    (``settings.auth.local.admin_name``, empty string for the default) and is
    required: a caller that omitted it would silently strip the deployment's renamed
    admin of its git-durability path.
    """
    from dfe_engine.auth.bootstrap import admin_account_name

    return username == admin_account_name(admin_name)


# -- Helpers --------------------------------------------------


def _cli_merge_command(gc: GitCrud, branch: str) -> str:
    """Git commands that merge a review branch, run in any clone of the deploy repo.

    Where the engine doesn't push, the branch is in its own clone alone, so they are run there.
    """
    # The branch can end in the caller's X-Request-ID, and an operator pastes this into a shell.
    base, branch = shlex.quote(gc.repo.merge_target()), shlex.quote(branch)
    if not gc.repo.pushes():
        return f"git switch {base} && git merge --no-ff {branch}"
    merge = f"git merge --no-ff origin/{branch}"
    return f"git fetch && git switch {base} && git pull --ff-only && {merge} && git push"


def _commit_message(username: str, summary: str, actor: str, request_id: str) -> str:
    """A standard-conforming commit message. Username rides an audit trailer.

    The scope stays the fixed ``account`` so the subject never exceeds the 50-char
    limit for a long username -- the username goes in a ``DFE-Account`` trailer.
    """
    return build_message(
        CommitContext(
            ctype="rbac",
            scope="account",
            summary=summary,
            actor=actor,
            request_id=request_id,
            trailers_extra={"DFE-Account": username},
        )
    )


# -- Write path -----------------------------------------------


def publish_account(
    gc: GitCrud | None,
    forge: ForgeProvider | None,
    *,
    environment: str,
    mode: str,
    username: str,
    doc: dict,
    summary: str,
    actor: str,
    request_id: str = "",
) -> WriteOutcome | None:
    """Mirror one account doc into the deploy repo. None when gitops is disabled.

    Routes through the governed write path: direct-to-main in dev/solo, a review
    PR in production+team. When production+team has no forge, the change is still
    committed to a review branch (never main) and the returned outcome carries the
    branch so the caller can hand back merge commands instead of failing.
    """
    if gc is None:
        return None

    message = _commit_message(username, summary, actor, request_id)

    def _write(branch: str) -> PublishResult:
        # The live account has changed by now, so the caller can't send this again.
        return gc.retry_on_conflict(
            lambda: gc.put(ACCOUNTS_CLASS, username, doc, actor, message, branch=branch)
        )

    return _route(
        gc,
        forge,
        environment=environment,
        mode=mode,
        username=username,
        summary=summary,
        what=f"local account '{username}'",
        actor=actor,
        request_id=request_id,
        write=_write,
    )


def publish_breakglass_hash(
    gc: GitCrud | None,
    forge: ForgeProvider | None,
    *,
    environment: str,
    mode: str,
    digest: str,
    summary: str,
    actor: str,
    request_id: str = "",
) -> WriteOutcome | None:
    """Commit a new ``breakglass`` hash to the governance settings. None without gitops.

    An engine whose live store is empty seeds the account from the committed hash
    (:func:`dfe_engine.auth.breakglass.seed`), so a password change that stopped at
    the live store would not survive a rebuild. Routed like an account
    change: direct to main in dev/solo, a review PR in production+team, a review
    branch and the merge command when that posture has no forge.
    """
    if gc is None:
        return None

    message = _commit_message(breakglass.USERNAME, summary, actor, request_id)

    def _write(branch: str) -> PublishResult:
        # Neither main nor a review branch takes an auth.yaml older than a peer's change.
        return gc.retry_on_conflict(
            lambda: gc.set_key(
                breakglass.CLASS,
                breakglass.NAME,
                breakglass.KEY_HASH,
                digest,
                actor,
                message=message,
                base_revision=gc.head_revision(),
                branch=branch,
            )
        )

    return _route(
        gc,
        forge,
        environment=environment,
        mode=mode,
        username=breakglass.USERNAME,
        summary=summary,
        what="the break-glass password hash",
        actor=actor,
        request_id=request_id,
        write=_write,
    )


class ReviewNotOpenedError(ForgeError):
    """The forge wouldn't open the review for a new token set, so no token was handed out.

    Attributes:
        leftover: The review branches that couldn't be deleted, each holding a set nobody
            was shown.
    """

    def __init__(self, message: str, *, leftover: list[str]) -> None:
        super().__init__(message)
        self.leftover = leftover


def publish_recovery_tokens(
    gc: GitCrud,
    forge: ForgeProvider | None,
    *,
    environment: str,
    mode: str,
    write: Callable[[str], PublishResult],
    summary: str,
    actor: str,
    request_id: str = "",
) -> WriteOutcome:
    """Route a new recovery token set as a break-glass hash change is routed.

    Direct to main in dev/solo, a review PR in production+team, a review branch and
    the merge command when that posture has no forge. So a stolen admin session on a
    reviewed deployment mints no live token until someone merges the review.

    Raises:
        ReviewNotOpenedError: The pull request can't be opened. The review branch is
            deleted first, since nobody was handed its tokens.
    """
    pushed: list[str] = []

    def _write(branch: str) -> PublishResult:
        res = write(branch)
        if branch and res.changed:
            pushed.append(landed_on(res, branch))
        return res

    try:
        return _route(
            gc,
            forge,
            environment=environment,
            mode=mode,
            username="recovery-tokens",
            summary=summary,
            what="a new recovery token set",
            actor=actor,
            request_id=request_id,
            write=_write,
        )
    except ForgeError as refused:
        leftover = []
        for branch in pushed:
            try:
                gc.repo.delete_review_branch(branch)
            except GitopsRemoteError as exc:
                leftover.append(branch)
                logger.warning(
                    "Review branch left behind for a token set nobody was handed",
                    branch=branch,
                    error=str(exc),
                )
        raise ReviewNotOpenedError(str(refused), leftover=leftover) from refused


def _route(
    gc: GitCrud,
    forge: ForgeProvider | None,
    *,
    environment: str,
    mode: str,
    username: str,
    summary: str,
    what: str,
    actor: str,
    request_id: str,
    write: Callable[[str], PublishResult],
) -> WriteOutcome:
    """Run one account write through the governed path, never onto a refused main.

    Production+team with no forge cannot open a PR, so the write goes to a review
    branch and the outcome carries it for the caller to hand back merge commands.
    """
    resource = f"account/{username}"
    try:
        return route_write(
            gc=gc,
            forge=forge,
            environment=environment,
            mode=mode,
            rbac_class=_RBAC_CLASS,
            resource=resource,
            actor=actor,
            title=f"account({username}): {summary}",
            body=(
                f"Persist {what} ({summary}) by {actor}. "
                "Opened for review because production+team may not commit to main."
            ),
            write=write,
            request_id=request_id,
        )
    except ReviewRequiredError:
        asked = pr_branch_name(_RBAC_CLASS, resource, request_id)
        res = write(asked)
        branch = landed_on(res, asked)
        logger.warning(
            "REVIEW REQUIRED: account change committed to a branch; no forge to open a PR",
            actor=actor,
            resource=resource,
            branch=branch,
        )
        return WriteOutcome(
            changed=res.changed,
            commit_sha=res.commit_sha,
            review_required=True,
            branch=branch,
        )


def state_from_outcome(gc: GitCrud | None, outcome: WriteOutcome | None) -> AccountGitState:
    """Build the durability state to return alongside a just-performed write."""
    if gc is None:
        return _FILE_SHARE_STATE
    if outcome is None or not outcome.review_required:
        # Direct / effective auto-merge: committed AND merged to main in one step.
        return AccountGitState(
            enabled=True,
            auto_merge=bool(outcome and outcome.auto_merged),
            committed=True,
            merged=True,
            pending=None,
        )
    # Review PR: committed to a branch (safe), not yet merged to main.
    pending = AccountGitPending(
        pr_url=outcome.pr_url,
        branch=outcome.branch,
        command=None if outcome.pr_url else _cli_merge_command(gc, outcome.branch or ""),
    )
    return AccountGitState(
        enabled=True, auto_merge=False, committed=True, merged=False, pending=pending
    )


# -- Steady-state read (setup-status) -------------------------


def steady_state(
    gc: GitCrud | None,
    account_store: AccountStore | None,
    username: str,
    *,
    environment: str,
    mode: str,
    forge: ForgeProvider | None = None,
) -> AccountGitState:
    """Durability state for a named account with no write in flight (setup-status).

    ``merged`` compares the deploy repo's tracked-branch copy to the live hash: on
    a review-PR deployment the rotated hash sits on a side branch while the tracked
    branch still has the old one, so ``merged`` stays false until the PR is merged
    (and the working clone next pulls it). While it is false, ``pending`` names the
    review branch holding the live hash and, with no *forge*, the command that merges
    it. Setup-status is public, so only the branches this clone already holds are
    read and nothing reaches the forge.
    """
    if gc is None or account_store is None:
        return _FILE_SHARE_STATE

    state = resolve_state(gc, environment=environment, mode=mode, warn=False)
    committed, on_main = True, None  # an account is committed on the tracked branch
    try:
        on_main = gc.get(ACCOUNTS_CLASS, username).get("password_hash")
    except ResourceNotFoundError:
        committed = False
    except Exception:
        note_unreadable(gc.repo_path, gc.repo.branch, _account_rel(gc, username))
    live = account_store.get(username)
    merged = live is not None and on_main == live.password_hash
    pending = None
    if committed and not merged and live is not None:
        pending = _open_review(gc, username, live.password_hash, forge=forge, fetch=False)
    return AccountGitState(
        enabled=True,
        auto_merge=state.effective,
        committed=committed,
        merged=merged,
        pending=pending,
    )


def _open_review(
    gc: GitCrud, username: str, password_hash: str, *, forge: ForgeProvider | None, fetch: bool
) -> AccountGitPending | None:
    """The unmerged review branch that carries *password_hash* for *username*, if any.

    With a *forge* the operator merges a PR this layer cannot look up, so only the
    branch is named. Without one it also gets the merge command. None when no branch
    holds the hash or the forge cannot be read.
    """
    try:
        branches = review_branches(gc, _password_file(username), password_hash, fetch=fetch)
    except GitopsRemoteError as exc:
        logger.warning("Review branches not read for the account", account=username, error=str(exc))
        return None
    if not branches:
        return None
    *_, branch = branches
    command = None if forge is not None else _cli_merge_command(gc, branch)
    return AccountGitPending(branch=branch, command=command)


def recovery_token_review(
    gc: GitCrud, issued_at: str, *, forge: ForgeProvider | None
) -> AccountGitPending | None:
    """The open review that would put a new recovery token set on main, the latest issued of several.

    None when none waits, and when the review branches can't be read.

    Args:
        gc: The deploy repo.
        issued_at: When main's set was issued, empty when it has none. An older set isn't new.
        forge: With one, the review is a pull request, so no merge command is given.
    """
    try:
        waiting = open_reviews(gc, recovery_tokens.SET_FILE, lambda found: found > issued_at)
    except GitopsRemoteError as exc:
        logger.warning("Review branches not read for the recovery tokens", error=str(exc))
        return None
    if not waiting:
        return None
    branch = max(waiting, key=waiting.__getitem__)
    command = None if forge is not None else _cli_merge_command(gc, branch)
    return AccountGitPending(branch=branch, command=command)


def _password_file(username: str) -> PasswordFile:
    """Where the deploy repo keeps *username*'s password."""
    if username == breakglass.USERNAME:
        return breakglass.PASSWORD_FILE
    return PasswordFile(ACCOUNTS_CLASS, username)


def _account_rel(gc: GitCrud, username: str) -> str:
    """The account file's deploy-repo-relative path (governance/rbac/accounts/<u>.yaml)."""
    cls = gc.resource_class(ACCOUNTS_CLASS)
    return f"{cls.directory}/{username}{cls.suffix}"


def remote_state(
    gc: GitCrud | None,
    account_store: AccountStore | None,
    username: str,
    *,
    environment: str,
    mode: str,
    forge: ForgeProvider | None = None,
) -> AccountGitState:
    """Fetch the deploy repo and report whether main now carries the live password.

    The step-2 poll for the review-PR path: after the operator merges the PR, this
    fetches remote main and flips ``merged`` true -- the running engine sees it
    without a pod re-clone, which the working-tree-only :func:`steady_state` cannot.
    Falls back to :func:`steady_state` when there is no remote (a local-init repo is
    its own truth), and to the file-share state when gitops is off.
    """
    if gc is None or account_store is None:
        return _FILE_SHARE_STATE
    if not gc.repo.has_remote:
        return steady_state(
            gc, account_store, username, environment=environment, mode=mode, forge=forge
        )

    state = resolve_state(gc, environment=environment, mode=mode, warn=False)
    content = gc.repo.read_remote_file(_account_rel(gc, username))
    live = account_store.get(username)
    merged = False
    if content is not None and live is not None:
        on_main = hash_at(gc, _password_file(username), gc.repo.branch, content)
        merged = on_main == live.password_hash
    pending = None
    if not merged and live is not None:
        pending = _open_review(gc, username, live.password_hash, forge=forge, fetch=True)
    # This poll only runs for the git-backed local admin after a committing write, so
    # the change is committed (on main if merged, else the review branch).
    return AccountGitState(
        enabled=True,
        auto_merge=state.effective,
        committed=True,
        merged=merged,
        pending=pending,
    )


def breakglass_state(
    gc: GitCrud | None,
    account_store: AccountStore | None,
    *,
    environment: str,
    mode: str,
) -> AccountGitState:
    """Whether the deploy repo's main carries the ``breakglass`` password the store serves.

    The remote is read where there is one, so a review merged on the forge shows as
    merged before this clone pulls it. A local-init repo is its own truth.
    """
    if gc is None or account_store is None:
        return _FILE_SHARE_STATE
    state = resolve_state(gc, environment=environment, mode=mode, warn=False)
    committed = breakglass.published_hash(gc)
    live = account_store.get(breakglass.USERNAME)
    merged = bool(committed) and live is not None and committed == live.password_hash
    return AccountGitState(
        enabled=True,
        auto_merge=state.effective,
        committed=bool(committed),
        merged=merged,
        pending=None,
    )


# -- Boot hydration -------------------------------------------


def hydrate_from_deploy_repo(
    gc: GitCrud | None,
    account_store: AccountStore,
    read_heads: Callable[[], BranchHeads] | None = None,
    *,
    leave: str = "",
) -> int:
    """Restore the live store from the deploy repo on boot. Returns the count restored.

    The deploy repo is the durable SSoT: a rebuilt pod starts with an empty
    ``auth_dir`` and this puts the persisted accounts back, so a rotated break-glass
    password survives the rebuild. Runs BEFORE the seed-admin-if-empty check, so a
    persisted admin is never overwritten by the shipped default. Best-effort: a
    missing/empty deploy repo just restores nothing.

    An account the live store still holds keeps the later of the two session ends
    (:func:`~dfe_engine.auth.accounts.later_session_end`), so a token it refused is
    not let back in, and that later end is committed back to the deploy repo. It also
    keeps its password while a review of that password is open
    (:func:`~dfe_engine.auth.password_reviews.password_at_start`). *read_heads* reads the
    deploy repo's branches, once for every account of a start. The account *leave* names is
    not restored.

    A file that doesn't load is logged and leaves its account as it is. So does an accounts
    folder that can't be listed.
    """
    if gc is None:
        return 0
    try:
        names = gc.list(ACCOUNTS_CLASS)
    except UnreadableResourceError as exc:
        logger.error(
            "Left every account as it is, the deploy repo's can't be listed", error=str(exc)
        )
        return 0
    if read_heads is None:
        read_heads = cache(partial(gc.repo.branch_heads, bound="read"))

    restored = 0
    for name in names:
        if name == leave:
            continue
        if not VALID_NAME.match(name):
            logger.error("Passed over an account file whose name no account can have", file=name)
            continue
        try:
            live = account_store.get(name)
        except Exception as exc:
            logger.error(
                "Left an account file that does not load as it is",
                account=name,
                error=type(exc).__name__,
            )
            continue
        try:
            doc = gc.get(ACCOUNTS_CLASS, name)
            durable = Account.model_validate({**doc, "username": name})
        except ResourceNotFoundError:
            continue
        except Exception:
            note_unreadable(gc.repo_path, gc.repo.branch, _account_rel(gc, name))
            if live is not None:
                account_store.unsettled[name] = live.password_hash
            continue
        if live is None:
            # The deploy repo is the durable authority, so it may hold a retired admin
            # the protected-name floor would otherwise refuse to write back disabled.
            account_store.put(durable, allow_protected=True)
            restored += 1
            continue
        on_main = None
        if live.password_hash != durable.password_hash:
            file = _password_file(name)
            on_main = password_at_start(gc, file, live, account_store, read_heads)
        try:
            account = account_store.merge(name, partial(_restored, durable, live, on_main))
        except KeyError:  # deleted since it was read
            continue
        if later_session_end(durable, account) != durable:
            publish_session_end(gc, account, actor="dfe-engine")
        restored += 1
    return restored


def _restored(
    durable: Account, read: Account, on_main: dict[str, Any] | None, now: Account
) -> Account:
    """What a start stores for an account: *durable*, with the later session end and the password that holds.

    That is *on_main*'s where the password is still the one *read* had, else the one it has *now*.
    """
    account = later_session_end(durable, now)
    if now.password_hash == durable.password_hash:
        return account
    if on_main is not None and now.password_hash == read.password_hash:
        return account.model_copy(update=on_main)
    return account.model_copy(update={field: getattr(now, field) for field in PASSWORD_STATE})


@lru_cache(maxsize=1024)
def _note_unsettled(repo: Path, username: str, error: str) -> None:
    """Log why a kept password is still unsettled, once for each reason."""
    logger.error(
        "Could not settle a kept password, and will try again",
        repo=str(repo),
        account=username,
        error=error,
    )


def settle_kept_passwords(gc: GitCrud, account_store: AccountStore) -> None:
    """Settle each password a start kept because the deploy repo's copy couldn't be read.

    An account with no open review takes main's password, as it would have at the start.
    One whose password has changed since is left as it is. One that can't be settled is
    kept for the next call. One whose password config gave it is committed instead.
    """
    for username, given in list(account_store.unpublished.items()):
        if _publish_given(gc, account_store, username, given):
            account_store.unpublished.pop(username, None)
    if not account_store.unsettled:
        return
    try:
        heads = gc.repo.branch_heads(bound="read")
    except GitopsRemoteError:
        return
    for username, kept in list(account_store.unsettled.items()):
        try:
            _settle_password(gc, account_store, username, kept, heads)
        except Exception as exc:
            _note_unsettled(gc.repo_path, username, type(exc).__name__)
            continue
        account_store.unsettled.pop(username, None)


def _settle_password(
    gc: GitCrud, account_store: AccountStore, username: str, kept: str, heads: BranchHeads
) -> None:
    """Give *username* main's password, unless the *kept* one stays or has changed since."""
    on_main = password_on_main(gc, _password_file(username), kept, heads)
    if on_main is None:
        return

    def settled(live: Account) -> Account:
        return live.model_copy(update=on_main) if live.password_hash == kept else live

    try:
        account = account_store.merge(username, settled)
    except KeyError:
        return
    if account.password_hash != on_main["password_hash"]:
        return
    logger.warning(
        "Took an account's password from the deploy repo: no review of the live one is open",
        account=username,
    )


def _publish_given(gc: GitCrud, account_store: AccountStore, username: str, given: str) -> bool:
    """Commit the password config gave *username* once the deploy repo's copy loads. Returns whether nothing is left to do."""
    try:
        live = account_store.get(username)
        if live is None or live.password_hash != given:
            return True
        if not copy_loads(gc, username):
            return False
        publish_direct(gc, live, summary="seed account")
        return gc.get(ACCOUNTS_CLASS, username).get("password_hash") == given
    except Exception as exc:
        _note_unsettled(gc.repo_path, username, type(exc).__name__)
        return False


def is_unpublished(gc: GitCrud, username: str, password_hash: str) -> bool:
    """Whether neither the deploy repo's main nor a review branch of it has *username*'s password.

    Raises:
        Exception: Main's copy of the file doesn't load.
    """
    file = _password_file(username)
    try:
        doc = gc.get(file.rbac_class, file.name)
    except ResourceNotFoundError:
        doc = {}
    held = (doc.get(file.section) or {}) if file.section else doc
    if held.get("password_hash") == password_hash:
        return False
    return not review_branches(gc, file, password_hash, fetch=False)


def publish_session_end(gc: GitCrud | None, account: Account, *, actor: str) -> bool:
    """Commit *account*'s ended sessions onto the deploy repo's copy (best-effort).

    The boot hydrate puts that copy back over the live store, so a session end that
    stops at the live store comes undone at the next start. Only the session state is
    written, straight to main on every posture: it only takes access away, and a
    password change still under review stays on its review branch. An account the
    deploy repo does not carry is never restored, so nothing is written for it.

    Returns:
        Whether the deploy repo's copy of the account carries the end.
    """
    if gc is None:
        return False
    # The clone's own tree answers for the account cheaply, so another account's
    # session end never waits on the forge.
    if not (gc.repo_path / _account_rel(gc, account.username)).is_file():
        return False
    try:
        _commit_session_state(gc, account, actor)
    except Exception as exc:  # durability is best-effort, never fail the caller
        logger.warning(
            "Session end not persisted to the deploy repo",
            account=account.username,
            error=str(exc),
        )
        return False
    return True


def _commit_session_state(gc: GitCrud, account: Account, actor: str) -> None:
    """Write the later session end onto the deploy repo's copy, conditional on its head."""
    for _ in range(_SESSION_END_ATTEMPTS):
        try:
            doc, revision = gc.get_with_revision(ACCOUNTS_CLASS, account.username)
        except ResourceNotFoundError:
            return
        durable = Account.model_validate({**doc, "username": account.username})
        merged = later_session_end(durable, account)
        changes = {
            field: getattr(merged, field)
            for field in _SESSION_STATE
            if getattr(merged, field) != getattr(durable, field)
        }
        if not changes:
            return
        message = _commit_message(account.username, "end sessions", actor, "")
        try:
            gc.put(
                ACCOUNTS_CLASS,
                account.username,
                {**doc, **changes},
                actor,
                message,
                base_revision=revision,
            )
            return
        except ConcurrencyConflictError:
            continue
    raise RuntimeError("the deploy repo kept moving under the session end")


def copy_loads(gc: GitCrud | None, username: str) -> bool:
    """Whether the deploy repo's copy of *username* loads, or there is none to write over."""
    if gc is None:
        return True
    try:
        Account.model_validate({**gc.get(ACCOUNTS_CLASS, username), "username": username})
    except ResourceNotFoundError:
        return True
    except Exception:
        return False
    return True


def publish_direct(
    gc: GitCrud | None,
    account: Account,
    *,
    summary: str,
    actor: str = "dfe-engine",
) -> None:
    """Direct-commit an account doc into the deploy repo (best-effort, never routed).

    For the changes that have to be durable the moment they happen: the admin
    seeded at boot, and the same account disabled when it is retired. A review PR
    nobody merges would leave the durable copy showing a live admin credential,
    which is the state both of those writes exist to settle.
    """
    if gc is None:
        return
    doc = account.model_dump(exclude={"username"})
    message = _commit_message(account.username, summary, actor, "")
    try:
        gc.retry_on_conflict(lambda: gc.put(ACCOUNTS_CLASS, account.username, doc, actor, message))
    except Exception as exc:  # durability is best-effort, never break startup
        logger.warning("Account change not persisted to the deploy repo", error=str(exc))
