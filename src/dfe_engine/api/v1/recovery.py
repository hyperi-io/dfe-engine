#  Project:      dfe-engine
#  File:         api/v1/recovery.py
#  Purpose:      Recovery sessions: the admin they make, and the recovery tokens that open them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Recovery router: what a break-glass or recovery-token session is for, and the tokens.

POST /api/v1/auth/recovery/admin  -> Create or reset a local admin, then end the session
POST /api/v1/auth/recovery/login  -> Sign in with a recovery token
GET  /api/v1/auth/recovery/tokens -> The current token set: when, by whom, how many left
POST /api/v1/auth/recovery/tokens -> Issue a new set, revoking the old one (admin)

Signing in as ``breakglass`` or with a recovery token opens a recovery session,
which holds no roles and reaches the admin route and sign-out alone
(:mod:`dfe_engine.api.recovery_session`). The admin route checks everything, makes
one local admin and then ends the session, so a leaked credential buys one audited
event and has to be used again for a second.

Every session is first bound to the username, so one that can't be ended afterwards
can only set that account again, and a write that stopped part way can be finished.
A token session is bound in the deploy repo, which spends the token. A break-glass
session is bound in its own account record: it must work while the forge is down, so
its binding, its admin and its end are this replica's own.
"""

import functools
import time
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator
from scalo.api import ProblemError, scalo_extra
from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.api.deps import (
    API_KEY_SUBJECT_PREFIX,
    CurrentUser,
    Settings,
    _get_client_ip,
    bound_account,
    bound_org,
    create_access_token,
    get_role_config,
    org_session_denied,
    provider_bindings,
    require_platform_action,
    require_recovery_tokens_reauth,
    throttled,
)
from dfe_engine.api.errors import ErrorCode
from dfe_engine.api.v1.account_groups import check_role_assignment
from dfe_engine.api.v1.auth import TokenResponse, end_caller_sessions, recovery_token_data
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth import account_durability, breakglass, recovery_tokens
from dfe_engine.auth.account_durability import (
    AccountGitPending,
    AccountGitState,
    ReviewNotOpenedError,
)
from dfe_engine.auth.accounts import (
    BCRYPT_MAX_PASSWORD_BYTES,
    Account,
    AccountExistsError,
    refuse_unhashable_password,
)
from dfe_engine.auth.admin_retirement import (
    account_holds_system_admin,
    is_system_admin_group,
)
from dfe_engine.auth.audit import (
    audit_account_change,
    audit_recovery_admin,
    audit_recovery_session_end,
    audit_recovery_token_login,
    audit_recovery_tokens_issued,
)
from dfe_engine.auth.auth_settings import AuthSettingsError
from dfe_engine.auth.bootstrap import MIN_ADMIN_PASSWORD_LENGTH
from dfe_engine.auth.models import Scope
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.auth.sessions import (
    AUTH_TIME_CLAIM,
    SESSION_CLAIM,
    session_ended,
    token_lifetime,
)
from dfe_engine.gitcrud.engine import DeployRepoBusyError
from dfe_engine.gitops.repo import (
    GitopsRefusedError,
    GitopsRemoteError,
    GitopsUnavailableError,
    PublishResult,
)
from dfe_engine.names import InvalidNameError, StoreName

router = APIRouter(prefix="/recovery", tags=["Recovery"])


class RecoverAdminRequest(BaseModel):
    """The local admin to create, or to put back on a password you choose."""

    username: StoreName = Field(
        description="A new account name, or an existing local account holding the admin role"
    )
    password: str = Field(
        min_length=MIN_ADMIN_PASSWORD_LENGTH,
        description=(
            f"Its new password; at least {MIN_ADMIN_PASSWORD_LENGTH} characters and "
            f"at most {BCRYPT_MAX_PASSWORD_BYTES} bytes"
        ),
    )

    @field_validator("password")
    @classmethod
    def _within_the_hash_limit(cls, value: str) -> str:
        return refuse_unhashable_password(value)


class RecoverAdminResponse(BaseModel):
    """The admin the recovery session made."""

    username: str = Field(description="The local admin")
    action: Literal["created", "reset"] = Field(
        description="created for a new account, reset for an existing admin's new password"
    )


def _refuse_target(request: Request, username: str, bound: str) -> tuple[Account | None, bool]:
    """Refuse, before anything is spent or written, any account the recovery can't finish.

    Args:
        request: The recovery request.
        username: The admin asked for.
        bound: The name the session is bound to, empty for none.

    Returns:
        The stored account, or None for a new one, and whether this session began
        making it and stopped before it held the role.

    Raises:
        ProblemError: 409 for an account that isn't the recovery's to change, 422 for a
            name no account can sign in under, 503 when the admin group can't give the role.
    """
    store = request.app.state.account_store
    if bound and bound != username:
        raise _bound_elsewhere(bound)
    if store.protected.matching(username) is not None:
        raise ProblemError(
            409,
            f"'{username}' is a recovery credential, so a recovery session cannot change it",
            code="protected_account",
        )
    try:
        account = store.get(username)
    except Exception as exc:
        # The fault's type alone: its text can quote the file.
        logger.warning(
            "Recovery named an account file that does not load",
            error=getattr(exc, "kind", type(exc).__name__),
        )
        raise ProblemError(
            409,
            f"The account file for '{username}' doesn't load. Name a new account.",
            code="conflict",
        ) from None
    if account is None:
        if store.taken_name(username) is not None:
            raise ProblemError(
                409, f"An account has the name '{username}' in another case", code="conflict"
            )
        # Such a name reads as a deleted account, which can't sign in.
        if username.endswith("-deleted"):
            raise ProblemError(422, "A name can't end in -deleted", code="validation_error")
        _refuse_dead_group(request)
        return None, False
    if account.external:
        raise ProblemError(
            409,
            f"'{username}' signs in through its identity provider, so recover it there",
            code="external_account",
        )
    groups = request.app.state.group_store.list()
    holds_admin = account_holds_system_admin(account, groups, bindings=provider_bindings(request))
    # A create that stopped part way leaves the account in the group by its own record alone.
    unfinished = bound == username and breakglass.GROUP in account.groups
    if account.is_link_record or account.is_soft_deleted or not (holds_admin or unfinished):
        raise ProblemError(
            409,
            f"'{username}' is not a local admin. Name a new account, or an existing "
            "local account holding the admin role.",
            code="not_a_local_admin",
        )
    denied = org_session_denied(org=account.org, request=request)
    if denied is not None:
        raise ProblemError(
            409,
            f"'{username}' belongs to a disabled organisation, so it couldn't sign in. "
            "Name a new account.",
            code=denied[0],
        )
    # Sign-in strips an account of another org of every admin group (org_role_groups_held).
    if account.org and account.org != bound_org(account_org="", request=request):
        raise ProblemError(
            409,
            f"'{username}' belongs to another organisation, so it can't hold the admin role. "
            "Name a new account.",
            code="not_a_local_admin",
        )
    if not holds_admin:
        _refuse_dead_group(request)
    return account, not holds_admin


def _refuse_dead_group(request: Request) -> None:
    """Refuse while the admin group can't give a member the admin role."""
    groups = request.app.state.group_store.list()
    if not is_system_admin_group(breakglass.GROUP, groups):
        raise ProblemError(
            503,
            f"The {breakglass.GROUP} group doesn't load with the admin role, so no admin "
            "can be made. Fix its group file.",
            code="service_unavailable",
        )


def _bound_elsewhere(name: str) -> ProblemError:
    return ProblemError(
        409,
        f"This session can only finish the admin '{name}'. Sign out, then sign in again "
        "for another name.",
        code="session_bound",
    )


def _session_ended() -> ProblemError:
    return ProblemError(
        401,
        "This session has ended; sign in again",
        code="session_ended",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _create_admin(request: Request, username: str, password: str) -> None:
    """Create *username* as a member of the admin group. Blocking: it hashes the password."""
    try:
        request.app.state.account_store.create(username, password, groups=[breakglass.GROUP])
    except AccountExistsError as exc:
        raise ProblemError(409, f"Account '{username}' already exists", code="conflict") from exc
    except InvalidNameError as exc:
        raise ProblemError(422, str(exc), code="validation_error") from exc
    request.app.state.group_store.add_member(breakglass.GROUP, username)


def _reset_admin(request: Request, account: Account, password: str) -> None:
    """Put *account* on *password*, enabled and unblocked. Blocking: it hashes the password."""
    store = request.app.state.account_store
    store.reset_password(account.username, password)
    if account.blocked or not account.enabled:
        store.update(account.username, enabled=True, blocked=False)


def _write_admin(
    request: Request, account: Account | None, unfinished: bool, username: str, password: str
) -> Literal["created", "reset"]:
    """Make the admin :func:`_refuse_target` passed. Blocking: it hashes the password."""
    if account is None:
        _create_admin(request, username, password)
        return "created"
    _reset_admin(request, account, password)
    if not unfinished:
        return "reset"
    request.app.state.group_store.add_member(breakglass.GROUP, username)
    return "created"


def _token_repo(request: Request) -> Any | None:
    """The deploy repo tokens are kept in, or None where one token couldn't be spent once.

    That is with gitops off, and with a remote the engine doesn't push to, where each
    clone would spend it again.
    """
    crud = getattr(request.app.state, "gitcrud", None)
    if crud is None or (crud.repo.has_remote and not crud.repo.pushes()):
        return None
    return crud


async def _bound_name(request: Request, token_id: str) -> str:
    """The name the token session is bound to, after refusing one with no deploy repo."""
    crud = _token_repo(request)
    if crud is None:
        raise _session_ended()
    return await run_blocking(recovery_tokens.bound_admin, crud, token_id)


async def _end_after_admin(request: Request, user: CurrentUser) -> bool:
    """End the session the admin was made with. Returns whether the deploy repo has the end.

    The admin is made and audited by now, so a failure is logged and not raised. The
    session is bound, so one left open can only set that admin again.
    """
    try:
        return (await end_caller_sessions(request, user)).published
    except (GitopsRemoteError, DeployRepoBusyError, AuthSettingsError, OSError) as exc:
        logger.warning("Recovery session not ended after its admin was made", error=str(exc))
        return False


@router.post(
    "/admin",
    response_model=RecoverAdminResponse,
    dependencies=[WRITE_TURN],
    responses={
        403: {
            "description": "The caller is not a recovery session (recovery_session_required), "
            "or the break-glass account is turned off (breakglass_disabled)"
        },
        409: {
            "description": "The account is a recovery credential (protected_account), signs "
            "in through an identity provider (external_account), is not a local admin "
            "(not_a_local_admin), has the name in another case (conflict) or belongs to a "
            "disabled organisation (org_disabled). Or the session can only finish "
            "another name (session_bound)",
        },
        422: {
            "description": "The body is invalid, or the name ends in -deleted (validation_error)"
        },
        503: {
            "description": "No admin was made: the token session couldn't be bound in the "
            "deploy repo, or the admin group can't give the role",
        },
    },
)
async def recover_admin(
    body: RecoverAdminRequest, user: CurrentUser, request: Request
) -> RecoverAdminResponse:
    """Create or reset a local admin with a recovery session, and end the session.

    A new name is created in the admin group. An existing local account holding the
    admin role takes the new password and is enabled and unblocked. Neither recovery
    credential, the bootstrap admin, an identity provider's account nor any other
    account can be named. Everything is checked before anything is written, so a
    refused name leaves the session as it was.

    The session is bound to the username before the admin is written, so a write that
    fails can be sent again, for that name alone. The session ends once the admin is
    made. Each admin is audited (``auth.recovery.admin``), and so is whether the end
    reached the deploy repo (``auth.recovery.session_end``). A session that couldn't be ended stays usable for that
    name until it expires. A token session is bound in the deploy repo, a break-glass
    one in this replica's account store, so it works while the deploy repo is
    unreachable.
    """
    if not user.recovery_session:
        raise ProblemError(
            403,
            "Only a recovery session can use this route: sign in as break-glass. "
            "An admin manages accounts through /api/v1/auth/accounts.",
            code="recovery_session_required",
        )
    claims = request.state.token_claims
    marker = claims.get(SESSION_CLAIM, "")
    token_id, breakglass_account = "", None
    if user.user_id.startswith(recovery_tokens.SUBJECT_PREFIX):
        token_id = user.user_id.removeprefix(recovery_tokens.SUBJECT_PREFIX)
        bound = await _bound_name(request, token_id)
    else:
        # Read again in the write turn: a request before this one may have ended the session.
        breakglass_account = bound_account(request, user.user_id)
        if breakglass_account is None or session_ended(breakglass_account, claims):
            raise _session_ended()
        gitcrud = getattr(request.app.state, "gitcrud", None)
        if not await run_blocking(breakglass.is_enabled, gitcrud):
            raise ProblemError(
                403, "The break-glass account is turned off", code="breakglass_disabled"
            )
        bound = breakglass_account.recovery_bound()
    existing, unfinished = _refuse_target(request, body.username, bound)
    # Both bindings check the session again. Signing out takes the write turn held here,
    # so it can't end the session between this and the write.
    if breakglass_account is None:
        name = await run_blocking(
            recovery_tokens.bind_session,
            request.app.state.gitcrud,
            token_id,
            marker,
            body.username,
            user.user_id,
        )
    else:
        name = await run_blocking(
            request.app.state.account_store.bind_recovery,
            breakglass_account.username,
            marker,
            body.username,
        )
    if name is None:
        raise _session_ended()
    if name != body.username:
        raise _bound_elsewhere(name)
    action = await run_blocking(
        _write_admin, request, existing, unfinished, body.username, body.password
    )
    # Audited before the session is ended, so no failure there loses the record.
    audit_recovery_admin(user.user_id, body.username, action, _get_client_ip(request))
    admin = request.app.state.account_store.get(body.username)
    audit_account_change(
        user.user_id,
        body.username,
        "created" if action == "created" else "password_reset",
        details={"groups": list(admin.groups) if admin else []},
    )
    published = await _end_after_admin(request, user)
    audit_recovery_session_end(user.user_id, body.username, published)
    return RecoverAdminResponse(username=body.username, action=action)


# Tokens carry 256 random bits, so the address is what the throttle holds back. Keying the
# name by token id keeps one caller's bad guesses from locking every operator out.
_THROTTLE_PREFIX = "recovery-token:"
# Longer than any token this engine issues, so an oversized body is refused before it is parsed.
_TOKEN_MAX_LENGTH = 128


class RecoveryLoginRequest(BaseModel):
    """A recovery token, as printed when the set was issued."""

    token: str = Field(description="The recovery token, dfe_rt_...", max_length=_TOKEN_MAX_LENGTH)


class RecoveryLoginResponse(TokenResponse):
    """A recovery session, and how many tokens of the set are left unused."""

    remaining: int = Field(description="Unused tokens left in the set after this one")


class IssueRecoveryTokensRequest(BaseModel):
    """How many tokens the new set holds."""

    count: int = Field(
        default=10, ge=1, le=recovery_tokens.MAX_SET, description="Tokens in the new set"
    )


class IssuedRecoveryTokens(BaseModel):
    """A new set, shown once."""

    tokens: list[str] = Field(
        description="Each opens one recovery session. Only their hashes are kept, so this "
        "is the only time they can be read."
    )
    issued_at: str = Field(description="When the set was issued, ISO-8601 UTC")
    remaining: int = Field(description="Unused tokens in the set")
    live: bool = Field(
        description="True when the set is on the deploy repo's main and its tokens work now. "
        "False while it waits on the review git.pending names, and the old set stays live."
    )
    git: AccountGitState = Field(description="Where the set's commit stands in the deploy repo")


class RecoveryTokenSet(BaseModel):
    """The current set, without the tokens."""

    issued_at: str = Field(description="When the set was issued. Empty when none has been.")
    issued_by: str = Field(description="The admin who issued it")
    issued: int = Field(description="Tokens in the set")
    remaining: int = Field(description="Unused tokens in the set")
    pending: AccountGitPending | None = Field(
        default=None,
        description="A new set waiting on review: the set above stays live until it merges. "
        "Null when none waits, or when the review branches can't be read. A review closed "
        "without merging counts until its branch is deleted.",
    )


async def require_admin_issuer(request: Request, user: CurrentUser) -> None:
    """FastAPI dependency: the caller must be able to grant the admin role a token can make.

    ``account:write`` alone is not enough: a custom role holding it would otherwise
    issue a set and make itself admin with one of the tokens.
    """
    if user.user_id.startswith(API_KEY_SUBJECT_PREFIX):
        # A key has no password to re-enter, so it can't pass the route's re-auth.
        raise ProblemError(
            403,
            "An API key can't issue recovery tokens: sign in as an admin",
            code="reauth_required",
        )
    floor = request.app.state.account_store.protected
    check_role_assignment(request, user, [floor.role], Scope())


def _require_deploy_repo(request: Request) -> Any:
    """The deploy repo the tokens live in, or 409 where there is none to hold them."""
    crud = _token_repo(request)
    if crud is None:
        raise ProblemError(
            409,
            "Recovery tokens need a deploy repo the engine pushes to: enable gitops, and "
            "gitops.push where it has a remote",
            code="recovery_tokens_unavailable",
        )
    return crud


async def _redeem(request: Request, token: str) -> recovery_tokens.Redeemed | None:
    """Open *token*'s session, or None when there is no repo for it or the token is refused."""
    crud = _token_repo(request)
    if crud is None:
        return None
    try:
        return await run_blocking(recovery_tokens.redeem, crud, token)
    except GitopsUnavailableError as exc:
        logger.warning("Recovery token not checked", error=str(exc))
        # The caller is anonymous, so the answer leaves out the deploy repo's address.
        raise ProblemError(
            503,
            "Recovery tokens don't work until the engine can use the deploy repo. "
            "Try again shortly.",
            code="service_unavailable",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from None
    except GitopsRefusedError:
        # Its own 503 handler, which names no address.
        raise
    except GitopsRemoteError as exc:
        logger.warning("Recovery token not checked", error=str(exc))
        raise ProblemError(
            503,
            "Recovery tokens don't work until the engine can use the deploy repo. "
            "The engine log says why.",
            code="service_unavailable",
        ) from None
    except AuthSettingsError as exc:
        logger.warning("Recovery token not checked", error=str(exc))
        # The caller is anonymous, so the file's fault stays in the log.
        raise ProblemError(
            503,
            "Recovery tokens don't work until the deploy repo's auth settings are fixed",
            code="service_unavailable",
        ) from None


@router.post(
    "/login",
    response_model=RecoveryLoginResponse,
    # Public, so the session-derived declaration skips it. The refusals are its own.
    responses={
        401: {"description": "Not an unused token of the current set (invalid_recovery_token)"},
        429: {
            "description": "Too many refused tokens from this address; Retry-After gives "
            "the seconds to wait",
        },
        503: {
            "description": "The deploy repo kept changing or stopped answering, so send the "
            "token again: it isn't spent until it makes an admin. Or its auth settings "
            "can't be used until fixed, or it refused the engine's push",
        },
    },
)
async def recovery_login(
    body: RecoveryLoginRequest, request: Request, settings: Settings
) -> RecoveryLoginResponse:
    """Open a recovery session with a recovery token.

    The session is the one break-glass opens: no roles, and only
    ``POST /api/v1/auth/recovery/admin`` and sign-out answer it. The token is spent
    when that route binds an admin to it, so one token makes one admin. Until then it
    signs in again, and the newer session stops the older. Every attempt it reads is
    audited (``auth.recovery_token.login``). A malformed, unknown, wrong, spent or
    revoked token is refused alike and counted against the address.
    """
    throttle = request.app.state.login_throttle
    client_ip = _get_client_ip(request)
    token_id = recovery_tokens.token_id_of(body.token)
    throttle_name = f"{_THROTTLE_PREFIX}{token_id or 'malformed'}"
    wait = throttle.retry_after(throttle_name, client_ip)
    if wait:
        audit_recovery_token_login(token_id, client_ip, False)
        raise throttled(request, wait)
    try:
        redeemed = await _redeem(request, body.token)
    except Exception:
        audit_recovery_token_login(token_id, client_ip, False)
        raise
    if redeemed is None:
        throttle.failed(throttle_name, client_ip)
        audit_recovery_token_login(token_id, client_ip, False)
        raise ProblemError(
            401,
            "That is not an unused recovery token",
            code="invalid_recovery_token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    audit_recovery_token_login(redeemed.token_id, client_ip, True, redeemed.remaining)
    user_id = recovery_tokens.subject(redeemed.token_id)
    now = int(time.time())
    lifetime = token_lifetime(
        now,
        now=now,
        expire_minutes=settings.api.jwt_expire_minutes,
        max_session_minutes=settings.api.max_session_minutes,
    )
    # No account backs the session: the token's entry in the deploy repo holds its marker.
    claims = {
        **recovery_token_data(user_id, get_role_config(request)),
        SESSION_CLAIM: redeemed.marker,
        AUTH_TIME_CLAIM: now,
    }
    token = create_access_token(
        data=claims, settings=settings, expires_delta=timedelta(seconds=lifetime), now=now
    )
    return RecoveryLoginResponse(
        access_token=token,
        expires_in=lifetime,
        user_id=user_id,
        roles=[],
        recovery_session=True,
        remaining=redeemed.remaining,
    )


@router.get(
    "/tokens",
    response_model=RecoveryTokenSet,
    openapi_extra=scalo_extra(verb="token-status"),
    dependencies=[Depends(require_platform_action(scopes_dict["account_read"]))],
)
async def get_recovery_tokens(request: Request) -> RecoveryTokenSet:
    """Report the current recovery token set: when it was issued, by whom, and how many are left.

    ``pending`` names the review a new set is waiting on.
    """
    crud = _require_deploy_repo(request)
    current = await run_blocking(recovery_tokens.status, crud)
    pending = await run_blocking(
        functools.partial(
            account_durability.recovery_token_review,
            crud,
            current.issued_at,
            forge=getattr(request.app.state, "forge", None),
        )
    )
    return RecoveryTokenSet(
        issued_at=current.issued_at,
        issued_by=current.issued_by,
        issued=current.issued,
        remaining=current.remaining,
        pending=pending,
    )


@router.post(
    "/tokens",
    status_code=201,
    response_model=IssuedRecoveryTokens,
    openapi_extra=scalo_extra(verb="issue-tokens"),
    dependencies=[
        WRITE_TURN,
        Depends(require_platform_action(scopes_dict["account_write"])),
        Depends(require_admin_issuer),
        Depends(require_recovery_tokens_reauth),
    ],
    responses={
        403: {
            "description": "The caller could not grant the admin role itself, or sent no "
            "re-auth grant for recovery-tokens (reauth_required)",
        },
        409: {"description": "No deploy repo the engine pushes to, so nowhere to keep the hashes"},
        503: {
            "description": "No tokens were issued: the deploy repo or a settings file can't "
            "be used, or the forge didn't open the review. Or the deploy repo stopped "
            "answering a push, so it isn't known whether the set was issued: look at "
            "issued_at and pending before issuing again",
        },
    },
)
async def issue_recovery_tokens(
    body: IssueRecoveryTokensRequest, user: CurrentUser, request: Request, settings: Settings
) -> IssuedRecoveryTokens:
    """Issue a new recovery token set, revoking the old set and every session it opened.

    The setup wizard's last step calls this, and an admin calls it again to rotate.
    A token makes an admin, so the caller must hold the admin role and a re-auth grant
    for the setting ``recovery-tokens``, which an API key can't have. The tokens are in this response only: the
    deploy repo keeps their SHA-384 hashes at ``governance/settings/auth.yaml``,
    beside the break-glass hash. The set is routed as a break-glass hash change is:
    live at once on a direct-commit deployment, live once the review merges in
    production+team (``live`` false, ``git.pending`` naming the review). A recovery
    session cannot call it, so a leaked token cannot replace the set.
    """
    crud = _require_deploy_repo(request)
    taken = await run_blocking(recovery_tokens.taken_ids, crud)
    issued = recovery_tokens.new_set(body.count, user.user_id, taken=taken)

    branches: list[str] = []

    def _write(branch: str) -> PublishResult:
        if branch:
            branches.append(branch)
        return recovery_tokens.write_set(crud, issued, user.user_id, branch=branch)

    publish = functools.partial(
        account_durability.publish_recovery_tokens,
        crud,
        getattr(request.app.state, "forge", None),
        environment=settings.env,
        mode=settings.gitops.mode,
        write=_write,
        summary=f"issue {body.count} recovery tokens",
        actor=user.user_id,
        request_id=request.headers.get("X-Request-ID", ""),
    )
    try:
        outcome = await run_blocking(publish)
    except ReviewNotOpenedError as exc:
        logger.warning("Review not opened for a new recovery token set", error=str(exc))
        left = "".join(
            f" Delete the branch {branch}: it holds a set nobody was shown."
            for branch in exc.leftover
        )
        raise ProblemError(
            503,
            "The forge didn't open the review, so no tokens were issued. The engine log "
            f"says why.{left}",
            code="service_unavailable",
        ) from None
    except GitopsRemoteError as exc:
        if not exc.unconfirmed:
            raise
        logger.warning("New recovery token set not confirmed", error=str(exc))
        left = "".join(
            f" The branch {branch} may be left behind: it holds a set nobody was shown."
            for branch in branches
        )
        raise ProblemError(
            503,
            "The deploy repo stopped answering, so it isn't known whether the set was "
            "issued. Look at issued_at and pending (GET /api/v1/auth/recovery/tokens) "
            f"before issuing again.{left}",
            code=ErrorCode.CHANGE_UNCONFIRMED,
        ) from None
    git = account_durability.state_from_outcome(crud, outcome)
    audit_recovery_tokens_issued(user.user_id, body.count)
    return IssuedRecoveryTokens(
        tokens=issued.tokens,
        issued_at=issued.issued_at,
        remaining=len(issued.tokens),
        live=git.merged,
        git=git,
    )
