#  Project:      dfe-engine
#  File:         api/v1/roles.py
#  Purpose:      Role CRUD REST endpoints (admin only)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Role management router -- CRUD for RBAC role definitions.

GET    /api/v1/auth/roles              -> List roles
GET    /api/v1/auth/roles/scopes       -> Casbin permission scopes for role editors
POST   /api/v1/auth/roles              -> Create role
GET    /api/v1/auth/roles/{name}       -> Get role
PUT    /api/v1/auth/roles/{name}       -> Update role
DELETE /api/v1/auth/roles/{name}       -> Delete role

Reads need role:read and writes role:write. A role write may grant only what its
caller holds system-wide, and an unscoped role only what the caller reads across
orgs with, so holding role:write never adds up to more than the caller already has.
"""

from dataclasses import replace
from typing import Literal, cast

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from scalo.api import ListParams, Page, ProblemError, filter_by_search, paginate

from dfe_engine.api.deps import (
    CurrentUser,
    live_role_config,
    require_action,
    require_role_reauth,
)
from dfe_engine.api.v1.account_groups import check_role_reach
from dfe_engine.auth import AuthContext, AuthorizationError, RoleConfig, Scope
from dfe_engine.auth.audit import audit_permission_denied, audit_role_change
from dfe_engine.auth.models import ungrantable_permissions
from dfe_engine.auth.rbac_scopes import casbin_scope_catalog, scopes_dict
from dfe_engine.auth.role_store import Role, RoleStore
from dfe_engine.auth.roles import scoped_role_refusal
from dfe_engine.governance.ch import request_ch_rbac_reconcile
from dfe_engine.names import StoreName

RoleResourceTypeQuery = Literal["core", "custom"]


router = APIRouter(prefix="/roles", tags=["Roles"])


MAX_ROLE_DESCRIPTION_LENGTH = 512


class CreateRoleRequest(BaseModel):
    """Body for creating a custom role."""

    model_config = ConfigDict(extra="forbid")

    # A /auth/roles/{name} path segment, so held to the rule the role routes can reach.
    name: StoreName = Field(description="Unique role name")
    description: str = Field(
        "", description="Human-readable description", max_length=MAX_ROLE_DESCRIPTION_LENGTH
    )
    permissions: list[str] = Field(description="Casbin-style permission patterns")
    scoped: bool = Field(False, description="When true, role is org-scoped at query time")


class UpdateRoleRequest(BaseModel):
    """Body for updating a custom role, where an omitted field keeps its value."""

    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(
        None, description="Replace description", max_length=MAX_ROLE_DESCRIPTION_LENGTH
    )
    permissions: list[str] | None = Field(None, description="Replace permission patterns")
    scoped: bool | None = Field(None, description="Replace org-scoped flag")


class RoleResponse(BaseModel):
    """A role as the API returns it."""

    name: str
    description: str
    permissions: list[str]
    scoped: bool
    resource_type: str = Field(description="core for system roles, custom for user-created roles")


class CasbinScopesResponse(Page[str]):
    """A page of assignable Casbin scopes, plus picker metadata."""

    wildcard: bool
    argo_namespace_prefix: str
    notes: str


def _role_response(role: Role) -> RoleResponse:
    return RoleResponse(
        name=role.name,
        description=role.description,
        permissions=role.permissions,
        scoped=role.scoped,
        resource_type=role.resource_type,
    )


def _refresh_role_config(request: Request) -> None:
    store: RoleStore = request.app.state.role_store
    request.app.state.role_config = store.load_config()
    # A role's scoped flag decides whether its groups' ClickHouse users are pinned to an org.
    request_ch_rbac_reconcile(request.app.state)


def _grant_details(role: Role) -> dict[str, object]:
    """What a role grants once written, for its audit event."""
    return {"permissions": role.permissions, "scoped": role.scoped}


def _refuse_scoped_writes(name: str, *, permissions: list[str], scoped: bool) -> None:
    """Refuse a scoped role granting more than reads and ``query:execute``.

    Raises:
        ProblemError: 422 ``scoped_role_not_read_only`` naming the role and the patterns.
    """
    refusal = scoped and scoped_role_refusal(name, permissions)
    if refusal:
        raise ProblemError(422, refusal, code="scoped_role_not_read_only")


def _refuse_ungrantable(
    request: Request, user: AuthContext, *, permissions: list[str], scoped: bool
) -> None:
    """Refuse a role definition granting a permission the caller does not hold system-wide.

    An unscoped role bound system-wide reads every org, so it counts only the
    permissions the caller reads every org with.

    Raises:
        AuthorizationError: 403 naming the permissions the caller does not hold.
    """
    if not request.app.state.settings.auth.enabled:
        return
    missing = ungrantable_permissions(
        user,
        permissions,
        Scope(),
        across_orgs=not scoped,
        role_config=live_role_config(request) or RoleConfig.load_builtin(),
    )
    if missing:
        reason = f"a role may grant only permissions you hold system-wide, not {missing}"
        if not scoped:
            reason += " (an unscoped role reads every org, so they must be held that way too)"
        audit_permission_denied(user.user_id, scopes_dict["role_write"], user.roles, reason)
        raise AuthorizationError(reason)


def _role_in_use(request: Request, role_name: str) -> bool:
    from dfe_engine.auth.groups import GroupStore

    group_store: GroupStore = request.app.state.group_store
    return any(role_name in group.roles for group in group_store.list())


@router.get(
    "/scopes",
    response_model=CasbinScopesResponse,
    dependencies=[Depends(require_action(scopes_dict["role_scopes"]))],
)
async def list_casbin_scopes(
    user: CurrentUser,
    query: ListParams,
    search: str | None = Query(
        None,
        description="Case-insensitive substring match on permission scope strings",
    ),
    prefix: str | None = Query(
        None,
        description="Return only scopes that start with this prefix (e.g. config:, argo:)",
    ),
) -> CasbinScopesResponse:
    """Return assignable Casbin permission scopes for role configuration."""
    data = casbin_scope_catalog()
    # catalog is dict[str, object] (heterogeneous values). Scopes is a list[str].
    rows = [{"scope": s} for s in cast("list[str]", data["scopes"])]
    if prefix:
        rows = [row for row in rows if str(row["scope"]).startswith(prefix)]
    rows = filter_by_search(rows, replace(query, search=search, search_fields=("scope",)))
    page = paginate(
        [str(row["scope"]) for row in rows], query, bound={"search": search, "prefix": prefix}
    )
    return CasbinScopesResponse(
        **page.model_dump(),
        wildcard=bool(data["wildcard"]),
        argo_namespace_prefix=str(data["argo_namespace_prefix"]),
        notes=str(data["notes"]),
    )


@router.post(
    "",
    response_model=RoleResponse,
    status_code=201,
    dependencies=[
        Depends(require_action(scopes_dict["role_write"])),
    ],
)
async def create_role(
    body: CreateRoleRequest,
    user: CurrentUser,
    request: Request,
) -> RoleResponse:
    """Create a new RBAC role granting no more than the caller holds."""
    _refuse_scoped_writes(body.name, permissions=body.permissions, scoped=body.scoped)
    _refuse_ungrantable(request, user, permissions=body.permissions, scoped=body.scoped)
    store: RoleStore = request.app.state.role_store
    try:
        role = store.create(
            body.name,
            description=body.description,
            permissions=body.permissions,
            scoped=body.scoped,
        )
    except ValueError as exc:
        raise ProblemError(409, str(exc), code="conflict") from exc
    _refresh_role_config(request)
    audit_role_change(user.user_id, role.name, "created", _grant_details(role))
    return _role_response(role)


@router.get(
    "",
    response_model=Page[RoleResponse],
    dependencies=[Depends(require_action(scopes_dict["role_read"]))],
)
async def list_roles(
    user: CurrentUser,
    request: Request,
    query: ListParams,
    resource_type: RoleResourceTypeQuery | None = Query(
        None,
        description="Return only roles with this resource_type (core or custom)",
    ),
    search: str | None = Query(
        None,
        description="Case-insensitive match on role name or description",
    ),
) -> Page[RoleResponse]:
    """List roles with pagination, for a caller holding role:read."""
    store: RoleStore = request.app.state.role_store
    roles = store.list()
    if resource_type is not None:
        roles = [role for role in roles if role.resource_type == resource_type]

    rows = [_role_response(role).model_dump() for role in roles]
    rows = filter_by_search(
        rows, replace(query, search=search, search_fields=("name", "description"))
    )
    summaries = [RoleResponse.model_validate(row) for row in rows]
    return paginate(summaries, query, bound={"resource_type": resource_type, "search": search})


@router.get(
    "/{name}",
    response_model=RoleResponse,
    dependencies=[Depends(require_action(scopes_dict["role_read"]))],
)
async def get_role(
    name: str,
    user: CurrentUser,
    request: Request,
) -> RoleResponse:
    """Get one role by name, for a caller holding role:read."""
    store: RoleStore = request.app.state.role_store
    role = store.get(name)
    if role is None:
        raise ProblemError(404, f"Role '{name}' not found", code="not_found")
    return _role_response(role)


async def refuse_role_update(
    body: UpdateRoleRequest, name: str, request: Request, user: CurrentUser
) -> None:
    """FastAPI dependency: answer a role update's own refusals before its re-auth grant is asked for."""
    store: RoleStore = request.app.state.role_store
    stored = store.get(name)
    if stored is None:
        raise ProblemError(404, f"Role '{name}' not found", code="not_found")
    permissions = stored.permissions if body.permissions is None else body.permissions
    scoped = stored.scoped if body.scoped is None else body.scoped
    _refuse_scoped_writes(name, permissions=permissions, scoped=scoped)
    if (permissions, scoped) != (stored.permissions, stored.scoped):
        # Every holder of the role keeps, gains or loses what it grants before and after.
        _refuse_ungrantable(request, user, permissions=stored.permissions, scoped=stored.scoped)
        _refuse_ungrantable(request, user, permissions=permissions, scoped=scoped)
    if scopes_dict["query_direct"] in set(permissions) - set(stored.permissions):
        check_role_reach(role=name, request=request, user=user)


@router.put(
    "/{name}",
    response_model=RoleResponse,
    dependencies=[
        Depends(require_action(scopes_dict["role_write"])),
        Depends(refuse_role_update),
        Depends(require_role_reauth),
    ],
)
async def update_role(
    name: str,
    body: UpdateRoleRequest,
    user: CurrentUser,
    request: Request,
) -> RoleResponse:
    """Update a role. A change to what it grants needs the caller to hold it before and after."""
    store: RoleStore = request.app.state.role_store
    try:
        role = store.update(
            name,
            description=body.description,
            permissions=body.permissions,
            scoped=body.scoped,
        )
    except KeyError:
        raise ProblemError(404, f"Role '{name}' not found", code="not_found") from None
    _refresh_role_config(request)
    audit_role_change(user.user_id, role.name, "updated", _grant_details(role))
    return _role_response(role)


@router.delete(
    "/{name}",
    status_code=204,
    dependencies=[
        Depends(require_action(scopes_dict["role_delete"])),
        Depends(require_role_reauth),
    ],
)
async def delete_role(
    name: str,
    user: CurrentUser,
    request: Request,
) -> None:
    """Delete a role no group holds, for a caller holding role:delete."""
    if _role_in_use(request, name):
        raise ProblemError(409, f"Role '{name}' is assigned to one or more groups", code="conflict")
    store: RoleStore = request.app.state.role_store
    try:
        store.delete(name)
    except ValueError as exc:
        raise ProblemError(409, str(exc), code="conflict") from exc
    except KeyError:
        raise ProblemError(404, f"Role '{name}' not found", code="not_found") from None
    _refresh_role_config(request)
    audit_role_change(user.user_id, name, "deleted")
