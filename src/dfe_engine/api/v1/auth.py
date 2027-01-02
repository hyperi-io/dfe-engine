"""Auth router -- login, token refresh, logout, user info, permissions.

POST /api/v1/auth/login             -> JWT token (LocalAuthProvider)
POST /api/v1/auth/refresh           -> Refreshed JWT token
POST /api/v1/auth/logout            -> End every session of the caller's account
GET  /api/v1/auth/me                -> Current user info
GET  /api/v1/auth/permissions       -> Resolved permissions for current user's roles
GET  /api/v1/auth/setup-status      -> Initial setup required? (public, pre-login)
POST /api/v1/auth/setup/retire-admin -> Retire the bootstrap admin (admin, or itself)
"""

import math
import time
from datetime import timedelta
from typing import Annotated, NamedTuple

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from scalo.api import McpHints, ProblemError, scalo_extra
from scalo.concurrency import run_blocking

from dfe_engine.api.deps import (
    CurrentUser,
    ReauthGrant,
    Settings,
    _get_client_ip,
    bound_account,
    bound_org,
    check_action,
    create_access_token,
    get_role_config,
    jwt_authority_for,
    org_session_denied,
    refuse_denied_account,
    refuse_without_grant,
    resolve_live_grants_for_user,
    session_accounts,
    throttled,
)
from dfe_engine.api.errors import ErrorCode
from dfe_engine.api.password_change import PASSWORD_CHANGE_CLAIM
from dfe_engine.api.recovery_session import RECOVERY_CLAIM
from dfe_engine.api.v1.hyperdx import hyperdx_identity
from dfe_engine.api.v1.oidc_login import TOKEN_COOKIE, token_cookie_secure
from dfe_engine.api.write_turn import WRITE_TURN, write_turn
from dfe_engine.auth import (
    account_durability,
    admin_retirement,
    auth_settings,
    breakglass,
    hyperdx_role,
    recovery_tokens,
)
from dfe_engine.auth.accounts import Account
from dfe_engine.auth.audit import (
    audit_account_change,
    audit_breakglass_login,
    audit_login_denied,
    audit_login_success,
)
from dfe_engine.auth.bootstrap import admin_account_name, admin_on_default_password
from dfe_engine.auth.local_provider import LocalAuthProvider
from dfe_engine.auth.login_throttle import LoginThrottle
from dfe_engine.auth.models import AuthContext, AuthenticationError, ScopedGrant, held_grants
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.auth.reauth import (
    REAUTH_HEADER,
    REAUTH_LIFETIME,
    ReauthKind,
    grant_target,
    mint_reauth_grant,
)
from dfe_engine.auth.roles import RoleConfig
from dfe_engine.auth.sessions import (
    SESSION_CLAIM,
    remaining_seconds,
    session_auth_time,
    session_claims,
    session_ended,
    token_lifetime,
)
from dfe_engine.auth.setup_status import SetupStatus, evaluate_initial_setup
from dfe_engine.names import StoreName
from dfe_engine.settings import DFESettings

router = APIRouter(prefix="/auth", tags=["Auth"])


class ReauthRequest(BaseModel):
    """Your own password, and the account you are about to edit."""

    kind: ReauthKind = Field("account", description="What the target names")
    password: str = Field(description="Your own password")
    target: StoreName = Field(
        description="The account, group, role, sign-in provider or API key you are about to change"
    )


class ReauthResponse(BaseModel):
    """A grant for editing one account."""

    grant: str = Field(
        description=f"Send it as the {REAUTH_HEADER} header on every edit of that account"
    )
    expires_in: int = Field(description="Seconds the grant stays valid")


def request_time() -> int:
    """The request's one reading of the clock, in whole epoch seconds."""
    return int(time.time())


RequestTime = Annotated[int, Depends(request_time)]


# -- Request / Response models ---------------------------------

# An email's limit, longer than any account name.
_USERNAME_MAX_LENGTH = 254
# bcrypt reads 72 bytes. Past this the body is refused before it is hashed.
_PASSWORD_MAX_LENGTH = 1024


class LoginRequest(BaseModel):
    """Body for a local login."""

    username: str = Field(
        description="Account name, or the email of a local account",
        max_length=_USERNAME_MAX_LENGTH,
    )
    password: str = Field(description="Plaintext password", max_length=_PASSWORD_MAX_LENGTH)


class TokenResponse(BaseModel):
    """The token a login issues, with the flags the UI acts on."""

    access_token: str = Field(description="JWT Bearer token")
    token_type: str = Field(default="bearer")
    expires_in: int = Field(description="Token lifetime in seconds")
    user_id: str = Field(description="Authenticated user ID")
    roles: list[str] = Field(description="User roles")
    default_credentials: bool = Field(
        default=False,
        description="True while the local admin still logs in on the shipped default "
        "password, read at this request, so the admin's own change clears it at once. "
        "Only reachable in a dev posture; the UI banners and forces a change.",
    )
    password_change_required: bool = Field(
        default=False,
        description="True when the account is on an issued password -- the bootstrap "
        "admin the deployment minted. The token works, but every route answers 403 "
        "password_change_required until POST /api/v1/auth/accounts/reset-password.",
    )
    recovery_session: bool = Field(
        default=False,
        description="True for a break-glass or recovery-token session. It holds no "
        "roles, and every route but POST /api/v1/auth/recovery/admin and "
        "POST /api/v1/auth/logout answers 403 recovery_session.",
    )


class UserResponse(BaseModel):
    """The calling user, their roles, permissions and org access."""

    org_id: str
    user_id: str
    roles: list[str]
    permissions: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)
    org_ids: list[str] = Field(
        default_factory=list,
        description="Orgs this user can browse in the data plane (Search). Empty "
        "means no org-scoped data access.",
    )
    external: bool = Field(
        description="True when the account authenticates through an identity provider",
    )
    blocked: bool = Field(
        description="True when an operator has blocked this account from holding a session",
    )
    disabled_at: str = Field(
        default="",
        description="When the account was disabled. Empty while it is enabled.",
    )
    blocked_at: str = Field(
        default="",
        description="When the account was blocked. Empty while it is not blocked.",
    )
    password_change_required: bool = Field(
        default=False,
        description="True until the account replaces an issued password. A console "
        "shows the change screen before anything else while it is set.",
    )
    hyperdx_role: str = Field(
        default="",
        description="The role dfe-hyperdx gates team-wide dashboard changes on, "
        "resolved from the account's groups at this request: 'admin' for a "
        "system-scope admin or infra_admin, else 'member'.",
    )
    hyperdx_identity: str = Field(
        default="",
        description="The ClickHouse username GET /api/v1/hyperdx/connection hands "
        "this session, without its password. dfe-hyperdx names the session's team "
        "after it. Empty when that read would refuse the session.",
    )


class PermissionsResponse(BaseModel):
    """The calling user's roles and the permissions they resolve to."""

    roles: list[str] = Field(description="User's assigned roles")
    permissions: list[str] = Field(description="Resolved permissions from all roles")


def _password_change_required(request: Request, user_id: str) -> bool:
    """Whether the session's account must replace an issued password first."""
    account = bound_account(request, user_id)
    return bool(account and account.password_change_required)


def _default_credentials(request: Request, settings: DFESettings) -> bool:
    """Whether the local admin is on the shipped default password as of this request."""
    local = settings.auth.local
    return admin_on_default_password(
        getattr(request.app.state, "account_store", None),
        admin_account_name(local.admin_name),
        local.admin_password,
        held=admin_retirement.sign_in_held(getattr(request.app.state, "gitcrud", None)),
    )


def _token_data(
    sub: str,
    org_id: str | None,
    roles: list[str],
    grants: list[ScopedGrant],
    groups: list[str],
    org_ids: list[str],
    *,
    change_required: bool,
    role_config: RoleConfig,
    recovery: bool = False,
) -> dict:
    """The claims a session token carries for this account.

    ``grants`` are ``roles`` with the scope the group files bind each at, which is
    what the fork's role claim is decided on. A token on an issued password carries
    no standing and says so in ``PASSWORD_CHANGE_CLAIM``: dfe-hyperdx admits a
    claim-less token to its default team, so it refuses one carrying that claim. A
    recovery session's token carries no standing either, and says so in
    ``RECOVERY_CLAIM``.
    """
    if recovery:
        return recovery_token_data(sub, role_config)
    if change_required:
        return {
            "sub": sub,
            "roles": [],
            "groups": [],
            "org_ids": [],
            hyperdx_role.CLAIM: hyperdx_role.role_claim([], role_config),
            PASSWORD_CHANGE_CLAIM: True,
        }
    return {
        "sub": sub,
        "org_id": org_id,
        "roles": roles,
        "groups": groups,
        "org_ids": org_ids,
        # dfe-hyperdx gates changing what a team sees on this one value.
        hyperdx_role.CLAIM: hyperdx_role.role_claim(grants, role_config),
    }


def recovery_token_data(sub: str, role_config: RoleConfig) -> dict:
    """The claims of a break-glass or recovery-token session: no roles, groups or orgs."""
    return {
        "sub": sub,
        "roles": [],
        "groups": [],
        "org_ids": [],
        hyperdx_role.CLAIM: hyperdx_role.role_claim([], role_config),
        RECOVERY_CLAIM: True,
    }


class SessionEnd(NamedTuple):
    """What ending the caller's sessions did.

    Attributes:
        ended: Whether this call ended one. A token session is ended by one caller alone.
        published: Whether the deploy repo holds the end, so a replica that reads it
            refuses the session too.
    """

    ended: bool
    published: bool


async def end_caller_sessions(request: Request, user: AuthContext) -> SessionEnd:
    """End every session of the caller's account, and say so in the audit trail and the deploy repo.

    A recovery-token session has no account, so its token's session is cleared in the deploy repo instead.

    Returns:
        What ended, and whether the deploy repo has it.
    """
    if user.user_id.startswith(recovery_tokens.SUBJECT_PREFIX):
        gc = getattr(request.app.state, "gitcrud", None)
        if gc is None:
            return SessionEnd(ended=False, published=False)
        token_id = user.user_id.removeprefix(recovery_tokens.SUBJECT_PREFIX)
        ended = await run_blocking(recovery_tokens.end_session, gc, token_id, user.user_id)
        return SessionEnd(ended=ended, published=True)
    account = bound_account(request, user.user_id)
    if account is None:
        return SessionEnd(ended=False, published=False)
    stored = request.app.state.account_store.end_sessions(account.username)
    audit_account_change(user.user_id, account.username, "sessions_ended")
    published = await persist_session_end(request, stored, actor=user.user_id)
    return SessionEnd(ended=True, published=published)


async def persist_session_end(request: Request, account: Account, *, actor: str) -> bool:
    """Commit *account*'s ended sessions to the deploy repo, which the next boot restores from.

    A commit and a push, so it runs on a worker thread.

    Returns:
        Whether the deploy repo's copy of the account carries the end.
    """
    gc = getattr(request.app.state, "gitcrud", None)
    return await run_blocking(account_durability.publish_session_end, gc, account, actor=actor)


def _mint(
    data: dict,
    account: Account | None,
    settings: DFESettings,
    *,
    auth_time: int,
    now: int,
    marker: str,
) -> tuple[str, int]:
    """Sign *data* with the session claims, returning the token and its lifetime in seconds.

    The token is issued at *now*, the reading its lifetime is capped against, so its
    ``exp`` is ``min(now + api.jwt_expire_minutes, auth_time + api.max_session_minutes)``.
    *marker* is the session marker of the record the caller was authenticated against,
    never *account* as read now (see :func:`~dfe_engine.auth.sessions.session_claims`).
    """
    lifetime = token_lifetime(
        auth_time,
        now=now,
        expire_minutes=settings.api.jwt_expire_minutes,
        max_session_minutes=settings.api.max_session_minutes,
    )
    claims = {**data, **session_claims(account, auth_time=auth_time, marker=marker)}
    token = create_access_token(
        data=claims, settings=settings, expires_delta=timedelta(seconds=lifetime), now=now
    )
    return token, lifetime


# -- Endpoints ------------------------------------------------


@router.post(
    "/login",
    response_model=TokenResponse,
    # Public, so the session-derived declaration skips it. The refusals are its own.
    responses={
        401: {
            "description": "Invalid username or password, or the account is disabled or blocked",
        },
        403: {
            "description": "The break-glass password is right, but the account is "
            "disabled in governance settings",
        },
        429: {
            "description": "Too many failed sign-ins for this username or from this "
            "address; Retry-After gives the seconds to wait",
        },
        503: {
            "description": "The local admin can't sign in until the deploy repo is cloned and "
            "its auth settings load; "
            "Retry-After gives the seconds to wait",
        },
    },
)
async def login(body: LoginRequest, request: Request, settings: Settings):
    """Authenticate with local credentials and receive a JWT token.

    The password check runs off the event loop. Failed attempts back off per
    username and per client address (``auth.login_throttle``). A waiting attempt is
    refused with 429 before the password is checked.
    """
    provider: LocalAuthProvider = request.app.state.auth_provider
    throttle: LoginThrottle = request.app.state.login_throttle
    client_ip = _get_client_ip(request)
    # An email resolves first, so it shares the account name's throttle.
    username = await run_blocking(provider.account_name, body.username)

    wait = throttle.retry_after(username, client_ip)
    if wait:
        audit_login_denied(username, "jwt", client_ip, "throttled")
        raise throttled(request, wait)

    gc = getattr(request.app.state, "gitcrud", None)
    admin_name = admin_account_name(settings.auth.local.admin_name)
    if (
        gc is not None
        and username == admin_name
        and await run_blocking(admin_retirement.sign_in_held, gc)
    ):
        audit_login_denied(username, "jwt", client_ip, "admin_retirement_unknown")
        # Anyone may ask, so the answer leaves out the deploy repo's address.
        seconds = math.ceil(gc.repo.next_attach_seconds)
        raise ProblemError(
            503,
            f"This account can't sign in yet, retry in {seconds}s",
            code=ErrorCode.SERVICE_UNAVAILABLE,
            headers={"Retry-After": str(seconds)},
        )

    # The break-glass account bypasses the IdP, so every attempt is audited.
    breakglass_off = False
    if username == breakglass.USERNAME:
        breakglass_off = not await run_blocking(breakglass.is_enabled, gc)
        audit_breakglass_login(client_ip, not breakglass_off, "disabled" if breakglass_off else "")

    try:
        auth_ctx = await run_blocking(
            provider.authenticate,
            username,
            body.password,
            request_id=request.headers.get("X-Request-ID"),
            client_ip=client_ip,
            user_agent=request.headers.get("User-Agent"),
        )
    except AuthenticationError as exc:
        throttle.failed(username, client_ip)
        # Audited here rather than in the app-wide 401 handler, which also answers
        # expired tokens on ordinary requests - those are already audited in deps.py.
        audit_login_denied(username, "jwt", client_ip, str(exc))
        raise
    if breakglass_off:
        # Only after the password passed, so a guesser gets the generic 401 and a failed
        # count, while the operator holding the password is told the switch is off.
        # Only a deploy repo can turn the account off, so there is one to name.
        gc = request.app.state.gitcrud
        where = f"{auth_settings.path(gc)} in the deploy repo"
        detail = (
            "The break-glass account is turned off. To turn it back on, set "
            f"{breakglass.KEY_ENABLED} to true in {where}."
        )
        if await run_blocking(auth_settings.current, gc) is None:
            detail = f"The break-glass account is turned off, because {where} could not be read."
        raise ProblemError(403, detail, code="breakglass_disabled")
    # After the password passed, as above, so only its holder learns the org is disabled.
    org_denied = org_session_denied(org=auth_ctx.org_id or "", request=request)
    if org_denied is not None:
        audit_login_denied(username, "jwt", client_ip, org_denied[0])
        raise ProblemError(401, org_denied[1], code=org_denied[0])
    throttle.succeeded(username)

    # The bound account's groups decide, as on every request: the provider sees members only, never linked sign-ins or the org-role rule.
    live = resolve_live_grants_for_user(request, auth_ctx.user_id)
    # Break-glass opens a recovery session, which holds no roles whatever its groups say.
    recovery = auth_ctx.user_id == breakglass.USERNAME
    roles = [] if recovery else live.roles

    # The password is exchanged for a token here, so this is the login the
    # audit trail counts - not the per-request token check in get_current_user.
    audit_login_success(auth_ctx.user_id, "jwt", client_ip, roles)

    change_required = _password_change_required(request, auth_ctx.user_id)
    data = _token_data(
        auth_ctx.user_id,
        bound_org(account_org=auth_ctx.org_id, request=request),
        roles,
        live.grants,
        live.groups,
        live.org_ids,
        change_required=change_required,
        role_config=get_role_config(request),
        recovery=recovery,
    )
    now = int(time.time())
    # Stamped with the record the password was checked against, never a later read.
    token, lifetime = _mint(
        data,
        bound_account(request, auth_ctx.user_id),
        settings,
        auth_time=now,
        now=now,
        marker=auth_ctx.session_marker or "",
    )
    # After minting, so the token is stamped from the record the password was checked against.
    request.app.state.account_store.record_sign_in(auth_ctx.user_id)

    return TokenResponse(
        access_token=token,
        expires_in=lifetime,
        user_id=auth_ctx.user_id,
        roles=data["roles"],
        default_credentials=await run_blocking(_default_credentials, request, settings),
        password_change_required=change_required,
        recovery_session=recovery,
    )


@router.post(
    "/refresh",
    response_model=TokenResponse,
    responses={
        401: {
            "description": "The session is older than api.max_session_minutes "
            "(session_expired), has ended, or no account backs it",
        },
    },
)
async def refresh_token(user: CurrentUser, request: Request, settings: Settings, now: RequestTime):
    """Refresh the current JWT token. Requires a valid existing token.

    The new token keeps the session's sign-in time, so a session renews only until
    it is ``api.max_session_minutes`` old, and no token outlives that.
    """
    account, named = session_accounts(request, user.user_id)
    claims = getattr(request.state, "token_claims", None)
    if claims is None:
        # The proxy path took it from the record it checked on this request.
        marker = user.session_marker or ""
    else:
        # Ended before any state check, so an ended session learns nothing of the
        # account. A token without a marker has no session to carry forward.
        marker = claims.get(SESSION_CLAIM)
        if not isinstance(marker, str) or session_ended(account, claims):
            raise ProblemError(
                401,
                "This session has ended; sign in again",
                code="session_ended",
                headers={"WWW-Authenticate": "Bearer"},
            )
    refuse_denied_account(account=named, request=request)
    # Each refresh issues a new expiry, so only a session an account backs may renew.
    if account is None and settings.auth.enabled:
        raise ProblemError(
            401,
            "No account is bound to this session",
            code="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )
    auth_time = session_auth_time(claims, now=now)
    left = remaining_seconds(
        auth_time, now=now, max_session_minutes=settings.api.max_session_minutes
    )
    if left <= 0:
        raise ProblemError(
            401,
            "The session is past its maximum age; sign in again",
            code="session_expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    change_required = _password_change_required(request, user.user_id)
    # Re-resolved, so a role or org taken away is gone from the next token too.
    live = resolve_live_grants_for_user(request, user.user_id)
    data = _token_data(
        user.user_id,
        user.org_id,
        live.roles,
        live.grants,
        live.groups,
        live.org_ids,
        change_required=change_required,
        role_config=get_role_config(request),
    )
    token, lifetime = _mint(data, account, settings, auth_time=auth_time, now=now, marker=marker)

    return TokenResponse(
        access_token=token,
        expires_in=lifetime,
        user_id=user.user_id,
        roles=data["roles"],
        default_credentials=await run_blocking(_default_credentials, request, settings),
        password_change_required=change_required,
    )


@router.post("/logout", status_code=204)
async def logout(user: CurrentUser, request: Request, settings: Settings) -> Response:
    """End every session of the caller's account, on every device.

    Each token minted for the account before this call is refused from now on,
    this one included, and the engine's login cookie is cleared. A peer that
    verifies engine tokens by signature alone still accepts one until it expires.
    """
    if user.recovery_session:
        # An admin being made with this session is finished first.
        async with write_turn(request):
            await end_caller_sessions(request, user)
    else:
        await end_caller_sessions(request, user)
    response = Response(status_code=204)
    response.delete_cookie(
        TOKEN_COOKIE, secure=token_cookie_secure(settings), httponly=True, samesite="lax"
    )
    return response


@router.get(
    "/me",
    openapi_extra=scalo_extra(mcp=McpHints(tool="dfe_my_access")),
    response_model=UserResponse,
)
async def get_me(user: CurrentUser, request: Request):
    """Get who the caller is, its org, its roles and what those let it do.

    A session on an issued password reports the flag and no roles, permissions,
    groups or orgs, because its token carries none until the change.

    ``hyperdx_role`` and ``hyperdx_identity`` are what dfe-hyperdx takes a
    session's dashboard role and team from. It caches this answer for 30 seconds,
    so a group change reaches dfe-hyperdx in that window rather than at token expiry.
    """
    role_config = get_role_config(request)
    permissions = sorted(role_config.resolve_permissions(user.roles))
    account = bound_account(request, user.user_id)
    return UserResponse(
        org_id=user.org_id,
        user_id=user.user_id,
        roles=user.roles,
        permissions=permissions,
        groups=user.groups,
        org_ids=user.org_ids,
        external=bool(account and account.external),
        blocked=bool(account and account.blocked),
        disabled_at=account.disabled_at if account else "",
        blocked_at=account.blocked_at if account else "",
        password_change_required=bool(account and account.password_change_required),
        hyperdx_role=hyperdx_role.role_claim(held_grants(user), role_config),
        hyperdx_identity=hyperdx_identity(request, user),
    )


@router.get("/permissions", response_model=PermissionsResponse)
async def get_permissions(user: CurrentUser, request: Request):
    """Get resolved permissions for the current user's roles."""
    role_config = get_role_config(request)
    all_perms = role_config.resolve_permissions(user.roles)

    return PermissionsResponse(
        roles=user.roles,
        permissions=sorted(all_perms),
    )


@router.get("/setup-status", response_model=SetupStatus)
def get_setup_status(request: Request) -> SetupStatus:
    """Report first-run setup state and what is configured (no auth -- pre-login UI).

    Driven by the setup state machine (``state_machines/setup.py``). The
    registries the wizard renders -- OIDC providers and organisations -- are
    returned while setup is outstanding and dropped once it completes, so a
    configured deployment does not serve its inventory to anonymous callers.
    The exception is the name and display name of each enabled OIDC provider,
    which stay (no configuration) because the login screen needs to know which
    IdPs to offer and what to call them. Accounts are never returned. The
    ``first_user`` step reports whether a real system admin of the deployment's own exists.
    """
    return evaluate_initial_setup(request)


async def require_retire_reauth(
    request: Request, settings: Settings, user: CurrentUser, reauth: ReauthGrant = ""
) -> None:
    """FastAPI dependency: another caller's re-auth grant for the bootstrap admin it retires. The admin retiring itself needs none."""
    admin_name = admin_account_name(settings.auth.local.admin_name)
    if user.user_id != admin_name:
        check_action(request, user, scopes_dict["account_write"])
        refuse_without_grant(reauth=reauth, request=request, target=admin_name, user=user)


@router.post(
    "/setup/retire-admin",
    response_model=SetupStatus,
    dependencies=[WRITE_TURN, Depends(require_retire_reauth)],
)
def retire_bootstrap_admin(
    user: CurrentUser,
    request: Request,
    settings: Settings,
) -> SetupStatus:
    """Retire the bootstrap admin: disable it and record the fact in the deploy repo.

    The deployment mints the admin password and the engine reissues it whenever
    the injected value changes, so until it is retired anyone able to write the
    Secret or ``.env`` can issue themselves the admin at the next boot. Retiring
    ends the reseed: the account stays disabled, the password may be deleted, and
    ``breakglass`` is the recovery path.

    The console keeps the bootstrap admin. Retiring it is an operator's policy
    choice made here. Refused unless the deployment already has an enabled
    admin-role account of its own -- ``retire_admin_available`` on the setup status
    is the same predicate. Returns the setup status, which now
    reports ``admin_retired``. Reversal is not an API: remove ``admin_retired``
    from ``governance/settings/auth.yaml`` in the deploy repo and restart. Then enable
    the account as another admin, and merge the review if that opens one.
    """
    from dfe_engine.state_machines.setup import (
        SETUP_MACHINE,
        SetupContext,
        retire_admin_available,
    )

    admin_name = admin_account_name(settings.auth.local.admin_name)
    # The account may always retire itself. Anyone else needs the admin role.
    if user.user_id != admin_name:
        check_action(request, user, scopes_dict["account_write"])

    ctx = SetupContext.from_app_state(request.app.state)
    if ctx.admin_retired:
        return evaluate_initial_setup(request)
    state = SETUP_MACHINE.evaluate(ctx)
    if not retire_admin_available(ctx, state.complete):
        raise ProblemError(
            409,
            "Retiring the bootstrap admin needs a completed setup, a deploy "
            "repo to record the fact in, and an enabled admin-role account "
            f"other than '{admin_name}' and '{breakglass.USERNAME}'",
            code="retire_admin_unavailable",
        )

    gc = request.app.state.gitcrud
    # The fact first: an account disabled without it is reseeded at the next boot.
    admin_retirement.set_retired(gc, user.user_id)
    store = request.app.state.account_store
    account = store.get(admin_name)
    if account is not None and account.enabled:
        # The ONE route allowed to disable a protected name: it has just committed
        # the retirement fact, and another admin-role account was a precondition.
        account = store.update(admin_name, enabled=False, allow_protected=True)
        account_durability.publish_direct(
            gc, account, summary="retire the bootstrap admin", actor=user.user_id
        )
    audit_account_change(user.user_id, admin_name, "retired the bootstrap admin")
    return evaluate_initial_setup(request)


@router.post("/reauth", response_model=ReauthResponse)
async def reauth(body: ReauthRequest, user: CurrentUser, request: Request) -> ReauthResponse:
    """Re-enter your password to earn a grant for editing one account, which every edit of it needs.

    403 ``invalid_password`` on a wrong password, counted against the sign-in throttle. 409 ``reauth_via_idp`` for a caller with no local password, who re-signs in at its identity provider instead.
    """
    client_ip = _get_client_ip(request)
    account = bound_account(request, user.user_id)
    if (account is None) or (account.external) or (not (account.password_hash)):
        raise ProblemError(
            409,
            "You sign in through an identity provider: confirm it is you there instead",
            code="reauth_via_idp",
        )
    throttle = request.app.state.login_throttle
    wait = throttle.retry_after(account.username, client_ip)
    if wait:
        audit_login_denied(account.username, "reauth", client_ip, "throttled")
        raise throttled(request, wait)
    store = request.app.state.account_store
    verified = await run_blocking(store.verify_account_password, account, body.password)
    if not (verified):
        throttle.failed(account.username, client_ip)
        audit_login_denied(account.username, "reauth", client_ip, "invalid_password")
        raise ProblemError(403, "Invalid password", code="invalid_password")
    throttle.succeeded(account.username)
    grant = mint_reauth_grant(
        authority=jwt_authority_for(request.app.state.settings),
        caller=user.user_id,
        target=grant_target(kind=body.kind, name=body.target),
    )
    return ReauthResponse(expires_in=int(REAUTH_LIFETIME.total_seconds()), grant=grant)
