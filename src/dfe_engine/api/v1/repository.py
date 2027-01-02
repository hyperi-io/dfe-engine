#  Project:      dfe-engine
#  File:         repository.py
#  Purpose:      Repository router - scope-aligned small-object store for dfe-ui
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Repository router - UI preferences and small objects.

GET    /api/v1/repository/preferences                     -> effective merged prefs
PATCH  /api/v1/repository/preferences                     -> JSON merge-patch (user layer)
GET    /api/v1/repository/objects/{scope}/{scope_id}/{namespace}        -> list metadata
GET    /api/v1/repository/objects/{scope}/{scope_id}/{namespace}/{key}  -> raw bytes
PUT    /api/v1/repository/objects/{scope}/{scope_id}/{namespace}/{key}  -> store bytes
DELETE /api/v1/repository/objects/{scope}/{scope_id}/{namespace}/{key}  -> tombstone

Scopes: system / org / group / user. For scope=system the path scope_id
must be "-" (stored as ""). Reads that are not visible return 404;
forbidden writes return 403.
"""

import functools
import json
from collections.abc import Callable, Coroutine
from datetime import datetime
from threading import Lock
from typing import Any, Literal

from clickhouse_connect.driver.exceptions import ClickHouseError
from fastapi import APIRouter, Body, Header, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from scalo.api import CliHints, ListParams, Page, ProblemError, paginate, scalo_extra
from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.api import body_limits
from dfe_engine.api.conventions import CLI_HIDDEN
from dfe_engine.api.deps import (
    ClickHouseClient,
    CurrentUser,
    Settings,
    check_action,
    is_action_allowed,
)
from dfe_engine.api.errors import backend_failure
from dfe_engine.api.middleware.access_log import route_template
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.models import AuthContext, Scope
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.names import VALID_NAME
from dfe_engine.orgs.tenant_scope import org_tenant_ids
from dfe_engine.repository.store import ConflictError, RepositoryStore, json_merge_patch
from dfe_engine.schema.require import SchemaNotAppliedError

_CH_UNAVAILABLE = (
    "The repository could not reach ClickHouse, retry shortly. The engine log has the reason"
)


class _ClickHouseRoute(APIRoute):
    """A route whose ClickHouse failures answer 503 with the reason logged, not sent.

    Every repository route reads or writes the store, so one handler here covers them
    all. Without it a server error such as MEMORY_LIMIT_EXCEEDED answers 500.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap the route's handler so a ClickHouse failure raises the 503."""
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
                return await handler(request)
            except (ClickHouseError, SchemaNotAppliedError) as exc:
                raise backend_failure(
                    503,
                    "clickhouse_unavailable",
                    _CH_UNAVAILABLE,
                    exc,
                    event="repository: ClickHouse failed",
                    route=route_template(request.scope),
                ) from exc

        return guarded


router = APIRouter(prefix="/repository", tags=["Repository"], route_class=_ClickHouseRoute)

# One per user who has patched preferences in this process.
_PREFS_LOCKS: dict[str, Lock] = {}

_VALID_SCOPES = ("system", "org", "group", "user")

# The closed set in the CONTRACT (path params render as an enum in OpenAPI so
# generated clients offer a select, not a text box). Literal keeps the runtime
# value a plain str. _VALID_SCOPES stays as the guard for direct helper calls.
RepositoryScope = Literal["system", "org", "group", "user"]

_PREFS_NAMESPACE = "preferences"
_PREFS_KEY = "default"


# -- Response models ------------------------------------------


class PreferencesResponse(BaseModel):
    """Effective merged preferences plus the caller's user-layer etag."""

    preferences: dict[str, Any]
    etag: str | None = None


class ObjectMetadata(BaseModel):
    """Metadata for a stored object (PUT response)."""

    scope: str
    scope_id: str
    namespace: str
    key: str
    content_type: str
    size: int
    updated_by: str
    updated_at: datetime
    etag: str


class ObjectEntry(BaseModel):
    """Metadata for one key in a namespace listing."""

    key: str
    content_type: str
    size: int
    updated_by: str
    updated_at: datetime
    etag: str


# -- Helpers --------------------------------------------------


def _store(client: Any, settings: Any) -> RepositoryStore:
    return RepositoryStore(client, database=settings.clickhouse.effective_data_database)


def _validation_error(message: str) -> ProblemError:
    return ProblemError(422, message, code="validation_error")


def _not_found() -> ProblemError:
    return ProblemError(404, "Object not found", code="not_found")


def _validate_names(namespace: str, key: str | None = None) -> None:
    if not VALID_NAME.match(namespace):
        raise _validation_error(f"Invalid namespace '{namespace}'")
    if key is not None and not VALID_NAME.match(key):
        raise _validation_error(f"Invalid key '{key}'")


def _map_scope(request: Request, scope: str, scope_id: str) -> tuple[Scope, str]:
    """Map path (scope, scope_id) to a Scope and the stored scope_id.

    system requires scope_id "-" (stored as ""). Group looks up the owning
    org from the GroupStore (404 for unknown groups).
    """
    if scope not in _VALID_SCOPES:
        raise _validation_error(f"Invalid scope '{scope}' (system, org, group, user)")
    if scope == "system":
        if scope_id != "-":
            raise _validation_error("scope_id must be '-' for system scope")
        return Scope(), ""
    if scope == "org":
        return Scope(type="org", id=scope_id), scope_id
    if scope == "group":
        group = request.app.state.group_store.get(scope_id)
        if group is None:
            raise _not_found()
        return Scope(type="group", id=scope_id, org=group.scope_org), scope_id
    return Scope(type="user", id=scope_id), scope_id


def _can_read(request: Request, user: AuthContext, scope: str, scope_id: str) -> bool:
    """Membership-or-grant read rule (see module docstring)."""
    if scope == "system":
        return True
    if scope == "user" and user.user_id == scope_id:
        return True
    if scope == "org" and scope_id in user.org_ids:
        return True
    if scope == "group" and scope_id in user.groups:
        return True
    mapped, _ = _map_scope(request, scope, scope_id)
    return is_action_allowed(request, user, scopes_dict["repository_read"], scope=mapped)


def _require_read(request: Request, user: AuthContext, scope: str, scope_id: str) -> str:
    """404 (not 403) when the layer is not visible - existence stays hidden."""
    _, stored_id = _map_scope(request, scope, scope_id)
    if not _can_read(request, user, scope, scope_id):
        raise _not_found()
    return stored_id


def _require_write(request: Request, user: AuthContext, scope: str, scope_id: str) -> str:
    """Owner may write the own user layer. Everything else needs repository:write."""
    mapped, stored_id = _map_scope(request, scope, scope_id)
    if scope == "user" and user.user_id == scope_id:
        return stored_id
    check_action(request, user, scopes_dict["repository_write"], scope=mapped)
    return stored_id


def _owners(
    request: Request, scope: str, scope_id: str, *, refuse_deleting: bool = False
) -> frozenset[tuple[str, str]] | None:
    """The group and orgs holding an org or group layer.

    An org goes with when it was made, which tells it from a later holder of its name.
    None where *refuse_deleting* and one of those orgs is being deleted.
    """
    registry = request.app.state.org_registry
    held: set[tuple[str, str]] = set()
    if scope == "org":
        orgs = [o for o in registry.list() if scope_id in (o.name, *org_tenant_ids(o))]
    elif scope == "group" and request.app.state.group_store.holds(scope_id):
        held.add((scope_id, ""))
        group = request.app.state.group_store.get(scope_id)
        orgs = [o for o in registry.list() if group is not None and o.name == group.scope_org]
    else:
        orgs = []
    if refuse_deleting and any(registry.being_deleted(org.name) for org in orgs):
        return None
    return frozenset(held | {(org.name, org.created_at) for org in orgs})


def _take_back(
    store: RepositoryStore, scope: str, scope_id: str, namespace: str, key: str, etag: str
) -> None:
    """Delete the object a write stored, unless a later write has replaced it."""
    stored = store.get(scope, scope_id, namespace, key)
    if stored is not None and stored["etag"] == etag:
        store.delete(scope, scope_id, namespace, key)


def _decode_json(record: dict[str, Any]) -> dict[str, Any] | None:
    """Parse a stored value as a JSON object, tolerating junk layers."""
    try:
        doc = json.loads(record["value"])
    except ValueError, UnicodeDecodeError:
        logger.warning(
            "Repository: unparseable preferences layer skipped",
            scope=record["scope"],
            scope_id=record["scope_id"],
        )
        return None
    return doc if isinstance(doc, dict) else None


def _preference_layers(user: AuthContext) -> list[tuple[str, str]]:
    """Merge order: system -> orgs (sorted) -> groups (sorted) -> user (wins)."""
    layers: list[tuple[str, str]] = [("system", "")]
    layers += [("org", org) for org in sorted(user.org_ids)]
    layers += [("group", group) for group in sorted(user.groups)]
    layers.append(("user", user.user_id))
    return layers


def _effective_preferences(
    store: RepositoryStore,
    user: AuthContext,
    *,
    user_doc_override: dict[str, Any] | None = None,
    user_etag_override: str | None = None,
) -> PreferencesResponse:
    """Deep-merge the caller's preference layers into one effective doc.

    ``user_doc_override`` lets PATCH splice in the doc it just wrote instead
    of racing the ReplacingMergeTree read-back.
    """
    merged: dict[str, Any] = {}
    user_etag: str | None = user_etag_override
    for scope, scope_id in _preference_layers(user):
        if scope == "user" and user_doc_override is not None:
            merged = json_merge_patch(merged, user_doc_override)
            continue
        record = store.get(scope, scope_id, _PREFS_NAMESPACE, _PREFS_KEY)
        if record is None:
            continue
        doc = _decode_json(record)
        if doc is None:
            continue
        merged = json_merge_patch(merged, doc)
        if scope == "user":
            user_etag = record["etag"]
    return PreferencesResponse(preferences=merged, etag=user_etag)


def _precondition_failed(current_etag: str | None) -> JSONResponse:
    headers = {"ETag": current_etag} if current_etag else None
    return JSONResponse(
        status_code=412,
        content={
            "code": "precondition_failed",
            "message": "If-Match does not match the stored etag",
        },
        headers=headers,
    )


# -- Preferences (dfe-ui fast path) ---------------------------


@router.get("/preferences", response_model=PreferencesResponse, openapi_extra=CLI_HIDDEN)
def get_preferences(
    user: CurrentUser,
    ch_client: ClickHouseClient,
    settings: Settings,
):
    """Effective merged preferences for the caller (system -> org -> group -> user)."""
    store = _store(ch_client, settings)
    return _effective_preferences(store, user)


@router.patch("/preferences", response_model=PreferencesResponse, openapi_extra=CLI_HIDDEN)
def patch_preferences(
    user: CurrentUser,
    ch_client: ClickHouseClient,
    settings: Settings,
    patch: dict[str, Any] = Body(..., description="RFC 7396 JSON merge patch"),
    if_match: str | None = Header(default=None, alias="If-Match"),
):
    """Apply a JSON merge patch to the caller's USER preference layer.

    The theme toggle is one call: ``PATCH {"theme": "dark"}``. ``null``
    removes a user-layer key (falling back to the inherited value).
    """
    store = _store(ch_client, settings)
    # Held from the read to the write, or two patches in flight drop one's keys.
    with _PREFS_LOCKS.setdefault(user.user_id, Lock()):
        current = store.get("user", user.user_id, _PREFS_NAMESPACE, _PREFS_KEY)
        current_doc = (_decode_json(current) or {}) if current else {}
        new_doc = json_merge_patch(current_doc, patch)

        payload = json.dumps(new_doc, separators=(",", ":")).encode("utf-8")
        if len(payload) > settings.repository.max_prefs_bytes:
            raise ProblemError(
                413,
                f"Preferences exceed {settings.repository.max_prefs_bytes} bytes",
                code="payload_too_large",
            )
        try:
            meta = store.put(
                "user",
                user.user_id,
                _PREFS_NAMESPACE,
                _PREFS_KEY,
                payload,
                "application/json",
                user.user_id,
                if_match=if_match,
            )
        except ConflictError as exc:
            return _precondition_failed(exc.current_etag)
    return _effective_preferences(
        store, user, user_doc_override=new_doc, user_etag_override=meta["etag"]
    )


# -- Objects (generic) ----------------------------------------


# The path reads as a get on {namespace}, which would share an id with the object read below.
@router.get(
    "/objects/{scope}/{scope_id}/{namespace}",
    response_model=Page[ObjectEntry],
    openapi_extra=scalo_extra(verb="list", cli=CliHints(hidden=True)),
)
def list_objects(
    query: ListParams,
    scope: RepositoryScope,
    scope_id: str,
    namespace: str,
    request: Request,
    user: CurrentUser,
    ch_client: ClickHouseClient,
    settings: Settings,
):
    """List object metadata in a (scope, scope_id, namespace)."""
    _validate_names(namespace)
    stored_id = _require_read(request, user, scope, scope_id)
    store = _store(ch_client, settings)
    return paginate(store.list(scope, stored_id, namespace), query)


@router.get("/objects/{scope}/{scope_id}/{namespace}/{key}", openapi_extra=CLI_HIDDEN)
def get_object(
    scope: RepositoryScope,
    scope_id: str,
    namespace: str,
    key: str,
    request: Request,
    user: CurrentUser,
    ch_client: ClickHouseClient,
    settings: Settings,
):
    """Raw object bytes with the stored Content-Type and ETag headers."""
    _validate_names(namespace, key)
    stored_id = _require_read(request, user, scope, scope_id)
    store = _store(ch_client, settings)
    record = store.get(scope, stored_id, namespace, key)
    if record is None:
        raise _not_found()
    return Response(
        content=record["value"],
        media_type=record["content_type"] or "application/octet-stream",
        headers={"ETag": record["etag"]},
    )


@router.put(
    "/objects/{scope}/{scope_id}/{namespace}/{key}",
    response_model=ObjectMetadata,
    openapi_extra=CLI_HIDDEN,
)
@body_limits.own_limit(
    "repository.max_object_bytes", lambda settings: settings.repository.max_object_bytes
)
async def put_object(
    scope: RepositoryScope,
    scope_id: str,
    namespace: str,
    key: str,
    request: Request,
    user: CurrentUser,
    ch_client: ClickHouseClient,
    settings: Settings,
    response: Response,
    if_match: str | None = Header(default=None, alias="If-Match"),
):
    """Store raw bytes (body) under a scope-aligned key."""
    _validate_names(namespace, key)
    # Looked for ahead of the body read, which a delete of the owner can outrun.
    owners = await run_blocking(
        functools.partial(_owners, request, scope, scope_id, refuse_deleting=True)
    )
    stored_id = _require_write(request, user, scope, scope_id)
    if owners is None:
        raise _not_found()

    body = await request.body()
    content_type = request.headers.get("Content-Type") or "application/octet-stream"

    store = _store(ch_client, settings)
    try:
        meta = await run_blocking(
            functools.partial(
                store.put,
                scope,
                stored_id,
                namespace,
                key,
                body,
                content_type,
                user.user_id,
                if_match=if_match,
            )
        )
    except ConflictError as exc:
        return _precondition_failed(exc.current_etag)
    if await run_blocking(functools.partial(_owners, request, scope, scope_id)) != owners:
        # A delete clears a layer only after its owner's record, so an unchanged owner keeps the write.
        await run_blocking(
            functools.partial(_take_back, store, scope, stored_id, namespace, key, meta["etag"])
        )
        raise _not_found()
    audit_resource_change(
        user.user_id, "repository_object", f"{scope}/{scope_id}/{namespace}/{key}", "updated"
    )
    response.headers["ETag"] = meta["etag"]
    return ObjectMetadata(**meta)


@router.delete(
    "/objects/{scope}/{scope_id}/{namespace}/{key}",
    status_code=204,
    openapi_extra=CLI_HIDDEN,
)
def delete_object(
    scope: RepositoryScope,
    scope_id: str,
    namespace: str,
    key: str,
    request: Request,
    user: CurrentUser,
    ch_client: ClickHouseClient,
    settings: Settings,
):
    """Tombstone an object (INSERT with is_deleted=1, never a mutation)."""
    _validate_names(namespace, key)
    stored_id = _require_write(request, user, scope, scope_id)
    store = _store(ch_client, settings)
    if not store.delete(scope, stored_id, namespace, key):
        raise _not_found()
    audit_resource_change(
        user.user_id, "repository_object", f"{scope}/{scope_id}/{namespace}/{key}", "deleted"
    )
