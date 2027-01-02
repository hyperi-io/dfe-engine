#  Project:      dfe-engine
#  File:         api/v1/orgs.py
#  Purpose:      Org CRUD REST endpoints (admin for write, read for list/get)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Organisation management router -- CRUD for customer organisations.

POST   /api/v1/orgs                -> Create org
GET    /api/v1/orgs                -> List orgs
GET    /api/v1/orgs/available-ids  -> Tenant ids the data carries
GET    /api/v1/orgs/{name}         -> Get org
PUT    /api/v1/orgs/{name}         -> Update org
DELETE /api/v1/orgs/{name}         -> Delete org

Write endpoints require admin role (org:write).
Read endpoints require org:read.

A hunt stores the tenant ids each customer org resolved to, so every create, update
and delete stores the org's tenant ids afresh in each hunt naming it, as one
deploy-repo change, before the org itself is written. A create or update is refused
a tenant id a hunt still reads for another org, on main or on a review branch not yet
merged, because in production+team the org is written while its hunts' rewrite waits
on review.

Your org, the one every record that names no org lands in, cannot be deleted or
disabled. An org another org's ingest credential binds, or a fetched source names,
cannot be deleted either. The apps'
tenancy is compiled from the orgs, so an update or delete is followed by the same
reconcile a source write runs.
"""

import functools
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from scalo.api import (
    FieldError,
    ListQuery,
    Page,
    ProblemError,
    filter_by_search,
    list_query,
    paginate,
    sort_by_order,
)
from scalo.concurrency import run_blocking
from scalo.logger import logger
from scalo.secrets import SecretsError

from dfe_engine.api.deps import (
    ClickHouseClient,
    CurrentUser,
    OptionalHuntConfigReg,
    Settings,
    check_action,
    get_source_registry_optional,
    held_org_names,
    is_action_allowed,
    reads_every_org,
    require_action,
    require_org_reauth,
)
from dfe_engine.api.errors import ErrorCode, backend_failure, listeners_problem
from dfe_engine.api.review import apply_review_headers, review_audit_detail
from dfe_engine.api.v1.accounts import delete_org_accounts
from dfe_engine.api.v1.oidc_providers import delete_org_providers
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth import Scope
from dfe_engine.auth.audit import audit_org_change, audit_resource_change
from dfe_engine.auth.models import AuthContext
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.delete_marks import MarkNotStoredError
from dfe_engine.gitcrud.routing import WriteOutcome
from dfe_engine.orgs.available_ids import OrgIdDiscoveryError
from dfe_engine.orgs.available_ids import available_org_ids as discover_available_org_ids
from dfe_engine.orgs.bound_records import (
    DamagedRecordFileError,
    OrgStores,
    damaged_files,
    damaged_files_naming,
    key_identifiers,
    refuse_protected_accounts,
    revoke_org_keys,
)
from dfe_engine.orgs.credential_lock import CredentialLock
from dfe_engine.orgs.ingest_credentials import IngestListener, RecordNotChangedError
from dfe_engine.orgs.lifecycle import OrgLifecycleManager
from dfe_engine.orgs.models import (
    MAX_ORG_DISPLAY_NAME_LENGTH,
    MAX_ORG_NAME_LENGTH,
    ORG_NAME_PATTERN,
    UNASSIGNED_ORG_ID,
    UNASSIGNED_REFUSAL,
    HomeOrgError,
    Org,
    TenantId,
)
from dfe_engine.orgs.registry import (
    OrgBoundError,
    OrgChangedError,
    OrgExistsError,
    OrgIdsMovedError,
    OrgRegistry,
    refuse_bound_delete,
)
from dfe_engine.orgs.role_groups import (
    OrgRecordsLeftError,
    check_org_role_groups,
    org_group_clash,
)
from dfe_engine.orgs.tenant_scope import colliding_org, collision_refusal, org_tenant_ids
from dfe_engine.orgs.token_listeners import ListenersNotStoredError
from dfe_engine.packs.orgs import reviews_naming

if TYPE_CHECKING:
    from dfe_engine.api.v1.sources import AppsSync

# What a cascade has changed by the time a listener added part way through stops it.
_NOT_DELETED = "The org was not deleted, but its accounts, keys and providers were already changed."
_DELETE_AGAIN = "Send the delete again."
_NOT_DISABLED = "The org was not disabled."
_DISABLE_AGAIN = "Send the request again."
_NOT_CHANGED = "The org was not changed."

# Writes take turns with the hunt routes, whose hunts an org write rewrites.
router = APIRouter(prefix="/orgs", tags=["Organisations"], dependencies=[WRITE_TURN])


# -- Request / Response models -----------------------------------------------


class CreateOrgRequest(BaseModel):
    """Body for creating an org."""

    name: str = Field(
        description="Unique org name (used as identifier)",
        max_length=MAX_ORG_NAME_LENGTH,
        pattern=ORG_NAME_PATTERN,
    )
    display_name: str = Field(
        default="", description="Human-readable label", max_length=MAX_ORG_DISPLAY_NAME_LENGTH
    )
    org_ids: list[TenantId] = Field(
        default_factory=list,
        description="Tenant IDs for ClickHouse row-level security",
    )

    @field_validator("name", "org_ids")
    @classmethod
    def _refuse_unassigned(cls, value: str | list[str]) -> str | list[str]:
        """Refuse the tenant id records naming no org take, as the name or among the tenant ids."""
        held = [value] if isinstance(value, str) else value
        if UNASSIGNED_ORG_ID in held:
            raise ValueError(UNASSIGNED_REFUSAL)
        return value


class UpdateOrgRequest(BaseModel):
    """Body for updating an org, where an omitted field keeps its value."""

    display_name: str | None = Field(
        None, description="Human-readable label", max_length=MAX_ORG_DISPLAY_NAME_LENGTH
    )
    org_ids: list[TenantId] | None = Field(None, description="Tenant IDs")
    enabled: bool | None = Field(None, description="Enable or disable the org")

    @field_validator("org_ids")
    @classmethod
    def _refuse_unassigned(cls, value: list[str] | None) -> list[str] | None:
        """Refuse the tenant id records naming no org take."""
        if (value is not None) and (UNASSIGNED_ORG_ID in value):
            raise ValueError(UNASSIGNED_REFUSAL)
        return value


class OrgResponse(BaseModel):
    """An org as the API returns it."""

    name: str
    display_name: str
    org_ids: list[str]
    enabled: bool
    created_at: str
    updated_at: str


class OrgUpdateResponse(OrgResponse):
    """An org after an update, and what the apps still need."""

    apps_sync_error: str | None = Field(
        default=None, description="Why the app overlays were not brought into step, if not"
    )
    restart_required: list[str] = Field(
        default_factory=list, description="One command per app that cannot take the change in place"
    )


class AvailableOrgIdsResponse(BaseModel):
    """The ``_org_id`` values found in the data database."""

    database: str = Field(description="Data database the ids were read from")
    org_ids: list[str] = Field(
        default_factory=list,
        description="Distinct _org_id values present across that database's tables",
    )


# -- Endpoints ---------------------------------------------------------------


@router.post(
    "",
    response_model=OrgResponse,
    status_code=201,
    dependencies=[
        Depends(require_action(scopes_dict["org_write"])),
    ],
)
async def create_org(
    body: CreateOrgRequest,
    user: CurrentUser,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
):
    """Create a new customer organisation (admin only).

    If the Search integration is enabled, the lifecycle manager handles
    team creation as part of org provisioning.  Failure is non-fatal.

    A hunt already naming the org, such as one whose org was deleted, has the new
    org's tenant ids stored first. A production+team posture routes that hunt
    change to review, and the ``X-DFE-Review-Required`` header says so.

    Whatever is still bound to the name is removed first: the admin and viewer groups, the
    accounts and sign-in providers, the API keys bound to it or naming only those groups,
    and the groups come off every other key. The create answers 503, creating nothing, when
    that cannot be done, and 409 for a name differing only in case from a stored group's.
    """
    registry: OrgRegistry = request.app.state.org_registry
    outcome = await run_blocking(
        functools.partial(
            _create_hunts_first, registry, _org_stores(request), hunts, body, user.user_id
        )
    )

    try:
        org = await _create_org(body, user, request)
    except Exception:
        await run_blocking(
            functools.partial(_hunts_as_stored, registry, hunts, body.name, user.user_id)
        )
        raise
    apply_review_headers(response, outcome)
    return _org_response(org)


async def _create_org(body: CreateOrgRequest, user: Any, request: Request) -> Org:
    registry: OrgRegistry = request.app.state.org_registry
    lifecycle: OrgLifecycleManager = request.app.state.org_lifecycle
    try:
        return await lifecycle.create_org(
            body.name,
            org_ids=body.org_ids,
            display_name=body.display_name,
            admin_id=user.user_id,
        )
    except DamagedRecordFileError as exc:
        raise _not_created(exc, f"{exc}.") from exc
    except OrgRecordsLeftError as exc:
        told = "what an earlier org of this name left could not be removed."
        raise _not_created(exc.__cause__ or exc, told) from exc
    # Another engine wrote the name or one of the ids since the checks above.
    except OrgExistsError as exc:
        raise ProblemError(409, f"Org '{body.name}' already exists", code="conflict") from exc
    except ValueError as exc:
        other = colliding_org(body.name, body.org_ids, registry.list())
        if other is None:
            raise
        raise _collision(name=body.name, org_ids=body.org_ids, other=other) from exc


def _hunts_as_stored(registry: OrgRegistry, hunts: Any, name: str, actor: str) -> None:
    """Store in the hunts the tenant ids the org holds now, after a change to it that failed.

    A failure here is logged, so the caller is told why the change itself failed.
    """
    try:
        org = registry.get(name)
        if org is None and name in registry.unreadable():
            return
        tenant_ids = None if org is None else org_tenant_ids(org)
        store_hunt_tenant_ids(hunts, name, tenant_ids, actor)
    except Exception as exc:
        logger.error(
            "hunts may hold other tenant ids than their org, save the org again",
            org=name,
            error=str(exc),
        )


def _collision(*, name: str, org_ids: list[str], other: Any) -> ProblemError:
    """409 ``conflict`` naming what a write shares with *other*, on the request field it came from."""
    detail, field = collision_refusal(name=name, org_ids=org_ids, other=other)
    return ProblemError(
        409,
        detail,
        code="conflict",
        errors=[FieldError(code="org_id_taken", detail=detail, field=field, location="body")],
    )


def _not_created(exc: BaseException, because: str) -> ProblemError:
    """503 ``service_unavailable`` for a create that wrote no org."""
    return backend_failure(
        503,
        ErrorCode.SERVICE_UNAVAILABLE,
        f"The org was not created, because {because} Fix what the server log names, then send "
        "the request again.",
        exc,
        event="org not created over an earlier org's records",
        route="/api/v1/orgs",
    )


def _org_stores(request: Request) -> OrgStores:
    """The stores holding what is bound to an org by its name."""
    state = request.app.state
    return OrgStores(
        groups=state.group_store,
        keys=state.api_key_store,
        accounts=state.account_store,
        providers=state.oidc_provider_registry,
        registry=state.org_registry,
        deploy_repo=getattr(state, "gitcrud", None),
    )


def _create_hunts_first(
    registry: OrgRegistry, stores: OrgStores, hunts: Any, body: CreateOrgRequest, actor: str
) -> WriteOutcome | None:
    """Refuse a taken name or a collision, then store the new org's tenant ids in its hunts.

    Raises:
        ProblemError: 409 ``conflict`` for a name taken, a tenant id another org holds or a
            stored group in the way of one of the new org's two, or 409
            ``tenant_id_held`` for a tenant id a hunt still reads for another org. Also
            409 ``conflict`` while a change to a pack, rule group or choice that names the
            org is in review.
    """
    if registry.get(body.name) is not None:
        raise ProblemError(409, f"Org '{body.name}' already exists", code="conflict")
    other = registry.holder_of(body.name, body.org_ids)
    if other is not None:
        raise _collision(name=body.name, org_ids=body.org_ids, other=other)
    registry.require_explained_ids(body.name, body.org_ids or [])
    if (clash := org_group_clash(group_store=stores.groups, org=body.name)) is not None:
        raise ProblemError(409, f"Org name '{body.name}' {clash}", code="conflict")
    identifiers = key_identifiers(group_store=stores.groups, org=body.name)
    if named := damaged_files_naming(identifiers=identifiers, stores=stores, org=body.name):
        told = DamagedRecordFileError(named)
        raise _not_created(told, f"{told}.")
    tenant_ids = org_tenant_ids(body)
    refuse_held_tenant_ids(hunts, body.name, tenant_ids)
    branches = reviews_naming(stores.deploy_repo, body.name) if stores.deploy_repo else []
    if branches:
        raise ProblemError(
            409,
            f"A change that names an earlier org '{body.name}' waits on review branch "
            f"{', '.join(branches)}. Merge or close that review, and delete its branch, first",
            code="conflict",
        )
    return store_hunt_tenant_ids(hunts, body.name, tenant_ids, actor)


_SEARCH_FIELDS = ("name", "display_name")


OrgsList = Annotated[
    ListQuery,
    Depends(
        list_query(
            order_by=("name", "display_name", "updated_at"),
            tiebreak="name",
            search=_SEARCH_FIELDS,
        )
    ),
]


@router.get(
    "",
    response_model=Page[OrgResponse],
)
def list_orgs(
    user: CurrentUser,
    request: Request,
    query: OrgsList,
):
    """List organisations visible to the caller, paginated.

    Platform holders of org:read at system scope see every org. Org-scope holders,
    and a system-bound ``scoped`` role, see only the orgs their grants cover.
    """
    registry: OrgRegistry = request.app.state.org_registry
    if reads_every_org(request, user, scopes_dict["org_read"]):
        visible = list(registry.list())
    else:
        visible = [
            o
            for o in registry.list()
            if is_action_allowed(
                request, user, scopes_dict["org_read"], scope=Scope(type="org", id=o.name)
            )
        ]
    rows = [_org_response(o).model_dump() for o in visible]
    rows = filter_by_search(rows, query)
    rows = sort_by_order(rows, query.order_by)
    summaries = [OrgResponse.model_validate(row) for row in rows]
    return paginate(summaries, query)


@router.get(
    "/available-ids",
    response_model=AvailableOrgIdsResponse,
    dependencies=[Depends(require_action(scopes_dict["org_write"]))],
)
def available_org_ids(
    user: CurrentUser,
    ch: ClickHouseClient,
    settings: Settings,
    limit: int | None = Query(
        default=None,
        ge=1,
        le=1000,
        description=(
            "Most tenant ids to return -- a suggestion list, not an export. "
            "Unset takes orgs.available_ids_limit (200 by default)"
        ),
    ),
) -> AvailableOrgIdsResponse:
    """Tenant ids the deployment's data actually carries (admin only).

    Suggestions for the org form's Organisation IDs field, so an operator picks
    an id that matches rows rather than typing one that matches none. Declared
    above ``/{name}`` so the literal path wins the match.
    """
    database = settings.clickhouse.effective_data_database
    try:
        org_ids = discover_available_org_ids(
            ch,
            database=database,
            limit=limit or settings.orgs.available_ids_limit,
            timeout_seconds=settings.orgs.available_ids_timeout_seconds,
        )
    except OrgIdDiscoveryError as exc:
        raise backend_failure(
            503,
            "discovery_failed",
            f"the tenant ids in {database} could not be read; the engine log has "
            "ClickHouse's reason",
            exc,
            event="tenant id discovery failed",
        ) from exc
    return AvailableOrgIdsResponse(database=database, org_ids=org_ids)


@router.get(
    "/{name}",
    response_model=OrgResponse,
)
def get_org(
    name: str,
    user: CurrentUser,
    request: Request,
):
    """Get a single organisation by name (org:read at that org's scope)."""
    check_action(request, user, scopes_dict["org_read"], scope=Scope(type="org", id=name))
    registry: OrgRegistry = request.app.state.org_registry
    org = registry.get(name)
    if org is None:
        raise ProblemError(404, f"Org '{name}' not found", code="not_found")
    return _org_response(org)


async def refuse_org_id_clash(body: UpdateOrgRequest, name: str, request: Request) -> None:
    """FastAPI dependency: refuse an org ID another org holds before the change's re-auth grant is asked for. The write checks again under its lock."""
    if body.org_ids is None:
        return
    registry = request.app.state.org_registry
    if registry.get(name) is None:
        return
    other = colliding_org(name, body.org_ids, registry.list())
    if other is not None:
        raise _collision(name=name, org_ids=body.org_ids, other=other)


@router.put(
    "/{name}",
    response_model=OrgUpdateResponse,
    dependencies=[
        Depends(require_action(scopes_dict["org_write"])),
        Depends(refuse_org_id_clash),
        Depends(require_org_reauth),
    ],
)
async def update_org(
    name: str,
    body: UpdateOrgRequest,
    user: CurrentUser,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
):
    """Update an organisation (admin only).

    The org's tenant ids are stored afresh in every hunt naming it before the org is
    written, which also repairs a hunt holding stale ones. A production+team posture
    routes that hunt change to review, and the ``X-DFE-Review-Required`` header says
    so. An org's name is its identity, so it cannot be changed here.

    A disable first closes the listeners its ingest credentials list, and answers 503,
    changing nothing, when the closed list cannot record them. A listener another write
    adds after that check is confirmed last, so a 503 or 409 there says the org's hunts
    were already changed.

    A disable takes the org's tokens off the receiver before it writes the org, and
    answers 503 with the org still enabled when that fails.
    """
    registry: OrgRegistry = request.app.state.org_registry
    if body.org_ids is not None:
        # An id a deleted org held is taken only once what it saved under it has gone.
        claiming: OrgLifecycleManager = request.app.state.org_lifecycle
        try:
            await claiming.claim(actor=user.user_id, markers=set(body.org_ids))
        except OrgRecordsLeftError as exc:
            damaged = isinstance(exc, DamagedRecordFileError)
            left = f"{exc}." if damaged else "what a deleted org left could not be removed."
            raise backend_failure(
                503,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"The org was not changed, because {left} Fix what the server log names, then "
                "send the request again.",
                exc if damaged else exc.__cause__ or exc,
                event="org not changed over a deleted org's records",
                route="/api/v1/orgs/{name}",
            ) from exc
    org, outcome = await run_blocking(
        functools.partial(
            _update_in_turn,
            request.app.state.org_update_lock,
            registry,
            hunts,
            name,
            body,
            user.user_id,
        )
    )
    synced = None
    if body.org_ids is not None or body.enabled is not None:
        synced = await run_blocking(functools.partial(reconcile_tenancy, request, user))
    apply_review_headers(response, outcome)
    return OrgUpdateResponse(
        **_org_response(org).model_dump(),
        apps_sync_error=synced.error if synced is not None else None,
        restart_required=synced.restart_required if synced is not None else [],
    )


def _write_org(
    registry: OrgRegistry,
    existing: Org,
    tenant_ids: list[str],
    held: frozenset[IngestListener],
    fields: dict[str, Any],
) -> tuple[Org, Org]:
    """Write *fields* over the org, returning it as read for the write and as written.

    What was saved under a dropped id goes, marked ahead of the write so a stop between keeps
    it. The write goes through only while the ids it read stand, so one another engine added
    meanwhile is read and marked too.

    Raises:
        OrgChangedError: The org went, or moved under a disable.
    """
    if not fields:
        return existing, existing
    if "org_ids" not in fields:
        return existing, registry.update(existing.name, held=held, **fields)
    while True:
        read = registry.get(existing.name)
        if read is None:
            raise OrgChangedError(f"Org '{existing.name}' changed")
        dropped = sorted(set(org_tenant_ids(read)) - set(tenant_ids))
        marking = registry.deletes.marking(read.name, dropped) if dropped else nullcontext()
        try:
            with marking:
                return read, registry.update(read.name, held=held, read_ids=read.org_ids, **fields)
        except OrgIdsMovedError:
            continue


def _update_in_turn(
    lock: CredentialLock,
    registry: OrgRegistry,
    hunts: Any,
    name: str,
    body: UpdateOrgRequest,
    actor: str,
) -> tuple[Org, WriteOutcome | None]:
    """Run one engine's org update at a time, so hunts and org record end with the same ids."""
    # A disable takes no turn: it refuses with 409 where the org moved under it.
    with nullcontext() if body.enabled is False else lock:
        known = registry.get(name) is not None
        try:
            return _update_org(registry, hunts, name, body, actor)
        except Exception:
            if known:
                _hunts_as_stored(registry, hunts, name, actor)
            raise
        finally:
            # A delete takes the ids out of the hunts once, perhaps before this put them in.
            if known and (registry.being_deleted(name) or registry.get(name) is None):
                store_hunt_tenant_ids(hunts, name, None, actor)


def _update_org(
    registry: OrgRegistry, hunts: Any, name: str, body: UpdateOrgRequest, actor: str
) -> tuple[Org, WriteOutcome | None]:
    """Store the org's tenant ids in its hunts, then write the org.

    Raises:
        ProblemError: 404 ``not_found``, 409 ``home_org`` for an update that would
            disable your org, 409 ``conflict`` for a
            tenant id another org holds or an org that moved under a disable, or 409
            ``tenant_id_held`` for one a hunt still reads for another org. 503 for a
            listener added after the first check that could not be closed.
        ListenersNotStoredError: Answered 503, a disable whose listeners could not be
            closed first.
    """
    existing = registry.get(name)
    if existing is None:
        raise ProblemError(404, f"Org '{name}' not found", code="not_found")
    try:
        registry.refuse_home_update(
            after=existing.model_copy(update=body.model_dump(exclude_none=True))
        )
    except HomeOrgError as exc:
        raise ProblemError(409, str(exc), code="home_org") from exc
    if body.org_ids is not None:
        other = registry.holder_of(name, body.org_ids)
        if other is not None:
            raise _collision(name=name, org_ids=body.org_ids, other=other)
        registry.require_explained_ids(name, body.org_ids)

    # Apply field updates
    update_fields: dict[str, object] = {}
    if body.display_name is not None:
        update_fields["display_name"] = body.display_name
    if body.org_ids is not None:
        update_fields["org_ids"] = body.org_ids
    if body.enabled is not None:
        update_fields["enabled"] = body.enabled

    after = existing.model_copy(update=update_fields)
    tenant_ids = org_tenant_ids(after)
    if body.org_ids is not None:
        refuse_held_tenant_ids(hunts, name, tenant_ids)
    held: frozenset[IngestListener] = frozenset()
    if not after.enabled:
        held = registry.hold_listeners(name)
        if registry.get(name) != existing:
            raise _org_moved(name)
    restored = nullcontext
    if body.enabled is False:
        registry.revoke_org(name)
        restored = functools.partial(_tokens_restored, registry, name)
    with restored():
        outcome = store_hunt_tenant_ids(hunts, name, tenant_ids, actor)
    unwritten = _NOT_DISABLED if body.enabled is False else _NOT_CHANGED
    try:
        with restored():
            before, org = _write_org(registry, existing, tenant_ids, held, update_fields)
    except OrgChangedError as exc:
        raise _org_moved(name, told=f"{unwritten} {_DISABLE_AGAIN}") from exc
    except KeyError as exc:  # another engine deleted it since the read above
        raise ProblemError(404, f"Org '{name}' not found", code="not_found") from exc
    except (SecretsError, RecordNotChangedError, MarkNotStoredError) as exc:
        raise _stopped(exc, f"{unwritten} {_DISABLE_AGAIN}") from exc
    except ListenersNotStoredError as exc:
        raise listeners_problem(
            exc, route="/api/v1/orgs/{name}", told=_NOT_DISABLED, again=_DISABLE_AGAIN
        ) from exc
    except ValueError as exc:  # another engine took one of the ids since the check above
        other = colliding_org(name, body.org_ids or [], registry.list())
        if other is None:
            raise
        raise _collision(name=name, org_ids=body.org_ids or [], other=other) from exc
    # An org ID change moves which rows the org's users read, so every change is on record.
    changes = {
        field: {"after": value, "before": getattr(before, field)}
        for field, value in update_fields.items()
        if getattr(before, field) != value
    }
    if changes:
        audit_org_change(admin_id=actor, change="updated", details=changes, org_name=name)
    return org, outcome


@router.delete(
    "/{name}",
    status_code=204,
    dependencies=[
        Depends(require_action(scopes_dict["org_delete"])),
        Depends(require_org_reauth),
    ],
)
async def delete_org(
    name: str,
    user: CurrentUser,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
):
    """Delete an organisation (admin only), and the ingest credentials it owns.

    Every hunt naming the org loses its stored tenant ids first and keeps the name,
    so it fails as ``unknown_customers`` and holds its watermark until it is edited,
    rather than reading the rows the org left behind. A production+team posture
    routes that hunt change to review, and the ``X-DFE-Review-Required`` header says so.

    An API key, account, sign-in provider or pack record file, or a file of the org's
    admin or viewer group, that does not load answers 503, changing nothing.

    An org a recovery account is bound to answers 403 ``protected_account``, changing nothing.

    Your org cannot be deleted, nor can an org another org's ingest credential binds or
    writes to, one owning a site another org's site forwards to, or one a fetched source
    names: each answers 409. So does any org while an ingest credential file does not
    load, because it may name the org. The listeners its ingest credentials
    list are closed first, and the delete answers 503, changing nothing, when the closed
    list cannot record them. A listener another write adds after that check is confirmed
    last, so a 503 there says what was already changed.

    The org's tokens come off the receiver before anything is deleted, and a delete that
    cannot do that answers 503 with the org kept. Send it again to finish.

    While it runs, an ingest credential write that depends on the org answers 409.

    Its accounts, sign-in providers and API keys go with it, and its admin and viewer
    groups, by name and by provider id, come off every other key. A key that named no
    other group is revoked too.

    The org's admin and viewer groups go last. When they cannot be removed the delete
    answers 500, saying the org is gone and the groups are left.
    """
    registry: OrgRegistry = request.app.state.org_registry
    try:
        await _delete_org(name, user, request, response, hunts)
    except Exception:
        if registry.get(name) is not None:
            await run_blocking(
                functools.partial(_hunts_as_stored, registry, hunts, name, user.user_id)
            )
        raise


async def _delete_org(
    name: str, user: Any, request: Request, response: Response, hunts: Any
) -> None:
    registry: OrgRegistry = request.app.state.org_registry
    groups = request.app.state.group_store
    keys = request.app.state.api_key_store
    with registry.deleting(name):
        try:
            outcome, held = await run_blocking(
                functools.partial(
                    _delete_hunts_first, registry, _org_stores(request), hunts, name, user.user_id
                )
            )
        except OrgBoundError as exc:
            raise _org_bound(exc, name, request, user) from exc
        # Everything bound to the org goes with it, and only after every refusal above.
        await delete_org_providers(actor=user.user_id, org=name, request=request)
        await run_blocking(
            functools.partial(delete_org_accounts, actor=user.user_id, org=name, request=request)
        )
        await run_blocking(
            functools.partial(
                revoke_org_keys,
                actor=user.user_id,
                identifiers=key_identifiers(group_store=groups, org=name),
                key_store=keys,
                org=name,
            )
        )

        lifecycle: OrgLifecycleManager = request.app.state.org_lifecycle
        left: OrgRecordsLeftError | None = None
        try:
            await lifecycle.delete_org(name, admin_id=user.user_id, held=held)
        except OrgRecordsLeftError as exc:
            left = exc  # The org is gone, so the apps still have to follow.
        except KeyError as exc:  # another engine deleted it first
            raise ProblemError(404, f"Org '{name}' not found", code="not_found") from exc
        except OrgBoundError as exc:
            raise _org_bound(exc, name, request, user, told=f"{_NOT_DELETED} ") from exc
        except (SecretsError, RecordNotChangedError) as exc:
            raise _stopped(exc, f"{_NOT_DELETED} {_DELETE_AGAIN}") from exc
        except ListenersNotStoredError as exc:
            raise listeners_problem(
                exc, route="/api/v1/orgs/{name}", told=_NOT_DELETED, again=_DELETE_AGAIN
            ) from exc
        await run_blocking(functools.partial(reconcile_tenancy, request, user))
        if left is not None:
            raise backend_failure(
                500,
                ErrorCode.INTERNAL_ERROR,
                f"The org is deleted, but removing what was bound to it failed, so its groups "
                f"'{name}-admins' and '{name}-viewers' may keep their members. An org created under "
                "this name removes them first.",
                left.__cause__ or left,
                event="org records not removed",
                route="/api/v1/orgs/{name}",
            ) from left
        apply_review_headers(response, outcome)


def _delete_hunts_first(
    registry: OrgRegistry, stores: OrgStores, hunts: Any, name: str, actor: str
) -> tuple[WriteOutcome | None, frozenset[IngestListener]]:
    """Refuse a delete the org's dependants forbid, then take its tenant ids out of its hunts.

    Raises:
        ProblemError: 404 ``not_found``, 409 ``home_org`` for your org,
            409 ``org_in_use`` for one a fetched source names, or 503
            ``service_unavailable`` where a record file or a file of its admin or viewer
            group does not load.
        OrgBoundError: Answered 409, another org's ingest credential still names it.
        ListenersNotStoredError: Answered 503, its listeners could not be closed first.

    Returns:
        The hunt write, and the listeners confirmed closed.
    """
    if registry.get(name) is None:
        raise ProblemError(404, f"Org '{name}' not found", code="not_found")
    try:
        registry.refuse_home_delete(name=name)
        # Under the lock, so a credential write admitted before the delete has landed.
        with registry.bearer_lock:
            refuse_bound_delete(name, registry.ingest_credentials)
    except HomeOrgError as exc:
        raise ProblemError(409, str(exc), code="home_org") from exc
    refuse_org_named_by_sources(name)
    try:
        check_org_role_groups(group_store=stores.groups, org=name)
    except OrgRecordsLeftError as exc:
        raise backend_failure(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "The org was not deleted, and nothing changed, because a file of its admin or "
            "viewer group does not load. Fix what the server log names, then send the "
            "request again.",
            exc.__cause__ or exc,
            event="org role groups not readable",
            route="/api/v1/orgs",
        ) from exc
    if damaged := damaged_files(stores):
        told = DamagedRecordFileError(damaged)
        raise backend_failure(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            f"The org was not deleted, and nothing changed, because {told}. Fix the file, then "
            "send the request again.",
            told,
            event="org delete over a record file that does not load",
            route="/api/v1/orgs",
        )
    refuse_protected_accounts(stores, name)
    held = registry.hold_listeners(name)
    # Holding a listener writes the deploy repo, long enough for another org's site to be made.
    refuse_bound_delete(name, registry.ingest_credentials)
    registry.revoke_org(name)
    with _tokens_restored(registry, name):
        return store_hunt_tenant_ids(hunts, name, None, actor), held


@contextmanager
def _tokens_restored(registry: OrgRegistry, name: str) -> Generator[None]:
    """Put org *name*'s tokens back where the write they were taken off for does not happen."""
    try:
        yield
    except RecordNotChangedError:
        # The org was to lose them, and the caller is told when they come back.
        raise
    except Exception:
        try:
            registry.revoke_dropped()
        except SecretsError as exc:  # the write's own failure must reach the caller
            logger.warning("org tokens not put back", org=name, error=str(exc))
        raise


def _org_bound(
    exc: OrgBoundError, name: str, request: Request, user: AuthContext, *, told: str = ""
) -> ProblemError:
    """409 ``org_bound``, naming the credentials only to a caller who reads every org's."""
    if held_org_names(request, user, scopes_dict["org_read"]) is None:
        why = str(exc)
    else:
        why = (
            f"Org '{name}' may still be named by another org's ingest credential, which an "
            "administrator of every org has to change or mend first"
        )
    return ProblemError(409, f"{told}{why}", code="org_bound")


def _stopped(exc: Exception, told: str) -> ProblemError:
    """503 for an org write its tokens or its record stopped after its first check."""
    if isinstance(exc, RecordNotChangedError):
        told = (
            f"{told} Until it succeeds, the next sync puts a token the org still holds back "
            "on the receiver."
        )
    return backend_failure(
        503,
        ErrorCode.SERVICE_UNAVAILABLE,
        told,
        exc,
        event="org write stopped",
        route="/api/v1/orgs/{name}",
    )


def _org_moved(name: str, *, told: str = "") -> ProblemError:
    """409 ``conflict`` for an org another write changed while a disable closed its listeners."""
    moved = f"Org '{name}' changed while this request was writing it"
    return ProblemError(
        409, f"{told} {moved}" if told else f"{moved}, retry", code=ErrorCode.CONFLICT
    )


def refuse_org_named_by_sources(name: str) -> None:
    """Refuse to remove an org a fetched source names, in any of its versions.

    Its fetcher would otherwise be compiled for an org that is gone and stop.

    Raises:
        ProblemError: 409 ``org_in_use`` naming each source.
    """
    registry = get_source_registry_optional()
    if registry is None:
        return
    named = sorted(
        source.source
        for source in registry.get_all_sources()
        if any(v.fetcher is not None and v.fetcher.org == name for v in source.versions.values())
    )
    if named:
        raise ProblemError(
            409,
            f"Org '{name}' is the org of fetched source(s) "
            f"{', '.join(named)}: move them to another org first",
            code="org_in_use",
        )


def reconcile_tenancy(request: Request, user: Any) -> AppsSync | None:
    """Recompile the tenancy the orgs and ingest credentials feed the apps. Never raises.

    A failure is logged, and the next org, credential or source write retries it.

    Returns:
        The overlay writes made and why they stopped, if they did. None for a
        deployment with no source registry, which has nothing to recompile.
    """
    from dfe_engine.api.v1.sources import reconcile_derived_apps

    registry = get_source_registry_optional()
    if registry is None:
        return None
    synced = reconcile_derived_apps(request, user, registry)
    if synced.error:
        logger.error("apps not reconciled with the orgs", error=synced.error)
    return synced


# -- Helpers -----------------------------------------------------------------


def refuse_held_tenant_ids(hunts: Any, org: str, tenant_ids: list[str]) -> None:
    """Refuse ``org`` a tenant id a hunt still reads for another org, on main or in review.

    A hunt holding a deleted or changed org's ids until its rewrite is merged would
    otherwise read the next org's rows under the old org's name.

    Args:
        hunts: The hunt registry, or None where the deployment carries none.
        org: The org being created or updated.
        tenant_ids: Its tenant ids once written.

    Raises:
        ProblemError: 409 ``tenant_id_held`` naming each hunt.
    """
    if hunts is None:
        return
    held = hunts.tenant_id_holders(org, tenant_ids)
    if not held:
        return
    where = ", ".join(
        f"hunt '{h.hunt}' reads {', '.join(h.tenant_ids)} for org '{h.org}' "
        + (f"once review branch '{h.branch}' merges" if h.branch else "on main")
        for h in held
    )
    raise ProblemError(
        409,
        f"Org '{org}' cannot take a tenant id a hunt still reads for another org: "
        f"{where}. Merge or close that review, or edit the hunt, first",
        code="tenant_id_held",
        held=[
            {"hunt": h.hunt, "org": h.org, "tenant_ids": h.tenant_ids, "branch": h.branch}
            for h in held
        ],
    )


def store_hunt_tenant_ids(
    hunts: Any, org: str, tenant_ids: list[str] | None, actor: str
) -> WriteOutcome | None:
    """Store ``org``'s tenant ids afresh in every hunt naming it, as one change.

    It runs before the org is written, so a hunt write that fails leaves the org as
    it was and the same request can be sent again.

    Args:
        hunts: The hunt registry, or None where the deployment carries none.
        org: The org being created, updated or deleted.
        tenant_ids: Its tenant ids once written, or None when it is being deleted.
        actor: Who changed the org.

    Returns:
        Where the hunt change landed, or None when no hunt changed or off gitops.
    """
    if hunts is None:
        return None
    names, outcome = hunts.store_org_tenant_ids(org, tenant_ids, created_by=actor)
    detail = {"org": org, **(review_audit_detail(outcome) or {})}
    for hunt in names:
        audit_resource_change(actor, "hunt", hunt, "updated", detail)
    return outcome


def _org_response(org: Org) -> OrgResponse:
    """Build an OrgResponse from an Org model."""
    return OrgResponse(
        name=org.name,
        display_name=org.display_name,
        # A record stored with no IDs answers with its name, the ID its rows carry.
        org_ids=org_tenant_ids(org),
        enabled=org.enabled,
        created_at=org.created_at,
        updated_at=org.updated_at,
    )
