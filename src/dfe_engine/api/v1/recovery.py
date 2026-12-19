#  Project:      dfe-engine
#  File:         api/v1/recovery.py
#  Purpose:      The one change a recovery session makes: create or reset a local admin
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Recovery router: what a break-glass session is for.

POST /api/v1/auth/recovery/admin -> Create or reset a local admin, then end the session

Signing in as ``breakglass`` opens a recovery session, which holds no roles and
reaches this route and sign-out alone (:mod:`dfe_engine.api.recovery_session`).
The route makes one local admin and ends the session that made it, so a leaked
credential buys one audited event and has to be used again for a second.
"""

import functools
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, field_validator
from scalo.api import ProblemError
from scalo.concurrency import run_blocking

from dfe_engine.api.deps import CurrentUser, _get_client_ip, provider_bindings
from dfe_engine.api.v1.auth import end_caller_sessions
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth import breakglass
from dfe_engine.auth.accounts import (
    BCRYPT_MAX_PASSWORD_BYTES,
    Account,
    AccountExistsError,
    refuse_unhashable_password,
)
from dfe_engine.auth.admin_retirement import account_holds_system_admin
from dfe_engine.auth.audit import audit_recovery_admin
from dfe_engine.auth.bootstrap import MIN_ADMIN_PASSWORD_LENGTH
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


def _refuse_target(request: Request, account: Account | None, username: str) -> None:
    """Refuse every account but a new name or an existing local system admin."""
    store = request.app.state.account_store
    if store.protected.is_protected(username):
        raise ProblemError(
            409,
            f"'{username}' is a recovery credential, so a recovery session cannot change it",
            code="protected_account",
        )
    if account is None:
        return
    if account.external:
        raise ProblemError(
            409,
            f"'{username}' signs in through its identity provider, so recover it there",
            code="external_account",
        )
    groups = request.app.state.group_store.list()
    holds_admin = account_holds_system_admin(account, groups, bindings=provider_bindings(request))
    if account.is_link_record or account.is_soft_deleted or not holds_admin:
        raise ProblemError(
            409,
            f"'{username}' is not a local admin. Name a new account, or an existing "
            "local account holding the admin role.",
            code="not_a_local_admin",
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


@router.post(
    "/admin",
    response_model=RecoverAdminResponse,
    dependencies=[WRITE_TURN],
    responses={
        403: {"description": "The caller is not a recovery session (recovery_session_required)"},
        409: {
            "description": "The account is a recovery credential (protected_account), signs "
            "in through an identity provider (external_account), or is not a local admin "
            "(not_a_local_admin)",
        },
    },
)
async def recover_admin(
    body: RecoverAdminRequest, user: CurrentUser, request: Request
) -> RecoverAdminResponse:
    """Create a local admin, or reset one, from a recovery session, which then ends.

    A new name is created in the admin group. An existing local account holding the
    admin role takes the new password and is enabled and unblocked. Neither recovery
    credential, the bootstrap admin, an identity provider's account nor any other
    account can be named. Every session the recovery credential holds ends once the
    admin is made, so a second change needs a second sign-in, and the audit trail
    records each one (``auth.recovery.admin``).
    """
    if not user.recovery_session:
        raise ProblemError(
            403,
            "Only a recovery session can use this route: sign in as break-glass. "
            "An admin manages accounts through /api/v1/auth/accounts.",
            code="recovery_session_required",
        )
    existing = request.app.state.account_store.get(body.username)
    _refuse_target(request, existing, body.username)
    if existing is None:
        await run_blocking(functools.partial(_create_admin, request, body.username, body.password))
        action: Literal["created", "reset"] = "created"
    else:
        await run_blocking(functools.partial(_reset_admin, request, existing, body.password))
        action = "reset"
    audit_recovery_admin(user.user_id, body.username, action, _get_client_ip(request))
    await end_caller_sessions(request, user)
    return RecoverAdminResponse(username=body.username, action=action)
