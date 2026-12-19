#  Project:      dfe-engine
#  File:         api/recovery_session.py
#  Purpose:      Hold a break-glass or recovery-token session to making one local admin
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The gate in front of a recovery session: break-glass, or a recovery token.

Both credentials exist for a deployment whose normal sign-in is gone, and both are
the ones most likely to leak: offline, long-lived and rarely watched. So a session
either one opens holds no roles and reaches two routes, making or resetting a local
admin and signing out. Every other authenticated route answers 403
``recovery_session``, so a stolen credential buys one audited admin, never quiet
standing, and never a way to rotate the recovery credentials themselves.

The gate runs in :func:`~dfe_engine.api.deps.get_current_user`, which every
authenticated route depends on, so a route added later is refused without being
named here.
"""

from fastapi import Request, status
from scalo.api import ProblemError

from dfe_engine.api.password_change import request_path
from dfe_engine.auth.audit import audit_permission_denied

# Token claim marking a recovery session. dfe-hyperdx refuses one through /auth/me, not by this.
RECOVERY_CLAIM = "recovery_session"

# The one change a recovery session exists to make.
RECOVER_ADMIN_ROUTE = ("POST", "/api/v1/auth/recovery/admin")

# Routes a recovery session may call. Neither takes a path parameter, so each
# matches the request path exactly.
ALLOWED_IN_RECOVERY: frozenset[tuple[str, str]] = frozenset(
    {RECOVER_ADMIN_ROUTE, ("POST", "/api/v1/auth/logout")}
)


def refuse_outside_recovery(request: Request, user_id: str) -> None:
    """Refuse a recovery session any route outside :data:`ALLOWED_IN_RECOVERY`.

    Args:
        request: The request being authenticated.
        user_id: The session's subject, for the audit trail.

    Raises:
        ProblemError: 403 ``recovery_session``.
    """
    route = (request.method, request_path(request))
    if route in ALLOWED_IN_RECOVERY:
        return
    method, path = RECOVER_ADMIN_ROUTE
    audit_permission_denied(user_id, " ".join(route), [], "recovery session")
    raise ProblemError(
        status.HTTP_403_FORBIDDEN,
        f"A recovery session may only create or reset a local admin ({method} {path}), or sign out",
        code="recovery_session",
    )


__all__ = [
    "ALLOWED_IN_RECOVERY",
    "RECOVERY_CLAIM",
    "RECOVER_ADMIN_ROUTE",
    "refuse_outside_recovery",
]
