#  Project:      dfe-engine
#  File:         src/dfe_engine/api/v1/sigma.py
#  Purpose:      REST API for Sigma rule conversion and source mapping
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Sigma router - rule listing, field mappings, and view generation.

Wraps ``SigmaSourceMapper`` for REST access to Sigma field resolution,
``SigmaCatalogStore`` for rule listing, and ``SigmaPropagator`` for turning
selected rules into DFE rules.
"""

import asyncio
import functools
from collections.abc import Callable
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from scalo.api import ListParams, Page, ProblemError, paginate
from scalo.logger import logger

from dfe_engine.api.deps import (
    CurrentUser,
    HuntConfigReg,
    RuleReg,
    Settings,
    refuse_unheld_orgs,
    refuse_unknown_orgs,
    registered_orgs,
    require_action,
)
from dfe_engine.api.errors import ErrorCode
from dfe_engine.api.review import ReviewFields, apply_routing_headers, set_review_headers
from dfe_engine.api.task_manager import TaskInfo, TaskManager, TaskStatus
from dfe_engine.api.v1.gitops import may_read_resource
from dfe_engine.api.v1.hunts import hunt_targets
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.clickhouse.quoting import plain_table_name
from dfe_engine.fieldmap.registry import FieldMapError
from dfe_engine.gitcrud import GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.governance.actions import HUNT_CLASS
from dfe_engine.hunts.hunt_target_check import DETECTION_TABLE
from dfe_engine.hunts.rule_creation_service import service_from_settings
from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.outbound_url import confine_outbound_url
from dfe_engine.schema.schema_builder_v2 import SchemaBuildError
from dfe_engine.schema.schema_loader import SchemaLoadError
from dfe_engine.sigma.catalog import (
    SigmaCatalogStore,
    SigmaProviderStore,
    SigmaSelectionStore,
    sync_provider,
)
from dfe_engine.sigma.propagation import PropagationError, SigmaPropagator
from dfe_engine.sigma.providers import ProviderConfig, ProviderKind, build_provider
from dfe_engine.sigma.views import (
    SigmaViewColumn,
    SigmaViewDefinition,
    SigmaViewError,
    SigmaViewStore,
)
from dfe_engine.source.models import Source
from dfe_engine.source.registry import SourceNotFoundError

router = APIRouter(prefix="/sigma", tags=["sigma"], dependencies=[WRITE_TURN])

_READ = Depends(require_action(scopes_dict["sigma_read"]))
_WRITE = Depends(require_action(scopes_dict["sigma_write"]))
# Provider register/update/delete accept a git URL / local directory (SSRF +
# path-reach) - admin-only, above the sigma:write a data_analyst holds (S1).
_ADMIN = Depends(require_action(scopes_dict["sigma_admin"]))


# -- Response models -----------------------------------------


class FieldMapping(BaseModel):
    """A single Sigma field -> column mapping."""

    sigma_field: str
    column_name: str


class SigmaViewResult(BaseModel):
    """Generated Sigma view DDL for a source."""

    source_name: str
    ddl: str | None = Field(description="DDL for the view, or null if no mappings")


class SourceMappingSummary(BaseModel):
    """Sigma mapping summary for a source."""

    source_name: str
    field_count: int
    mappings: list[FieldMapping]


class LogsourceMatch(BaseModel):
    """A source matching a Sigma logsource selector."""

    source: str
    display_name: str = ""


class SigmaViewWriteRequest(BaseModel):
    """Create/replace body for a source's Sigma view definition (source_name is the path).

    Each column maps a Sigma field to a real source column OR a path inside the
    source's ``_json`` payload (a JSON-derived column). The ``SigmaViewColumn``
    validator enforces exactly one per column.
    """

    description: str = Field(default="", description="Human-readable description")
    columns: list[SigmaViewColumn] = Field(
        default_factory=list, description="Sigma-aligned column mappings"
    )
    include_source_columns: bool = Field(
        default=True, description="Also SELECT * (keep the base table columns in the view)"
    )


class SigmaViewSummary(BaseModel):
    """A row in the stored-view-definition list."""

    source_name: str
    description: str = ""
    column_count: int = 0
    json_derived_count: int = 0


# -- Dependencies --------------------------------------------


def _view_store_or_none(request: Request) -> SigmaViewStore | None:
    """A SigmaViewStore when gitops is enabled, else None (generation degrades)."""
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None:
        return None
    return SigmaViewStore(gc, posture=_posture(request))


def _posture(request: Request) -> WritePosture:
    """Where the request's sigma writes land: main, or a review branch in production+team."""
    return WritePosture.from_settings(
        request.app.state.settings, forge=getattr(request.app.state, "forge", None)
    )


def _table_columns_loader(request: Request) -> Callable[[Source], list[str]]:
    """Column names of a source's table, composed the way its deploy composes them.

    Raises SchemaBuildError or SchemaLoadError when the source's schema cannot load.
    """
    from dfe_engine.schema.derived_registry import derived_reference_root
    from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2, inherited_builder_kwargs

    settings = request.app.state.settings
    builder = SchemaBuilderV2(
        schemas_base_dir=settings.schemas.schemas_dir or None,
        derived_base_dir=derived_reference_root(settings),
        **inherited_builder_kwargs(settings),
    )

    def columns_for(source: Source) -> list[str]:
        return [col.name for col in builder.load_columns_for_source_version(source)]

    return columns_for


def _get_source_mapper(request: Request, *, with_columns: bool = False):
    """Build a SigmaSourceMapper from app state registries.

    A stored view definition (when gitops is enabled) drives generation over the
    static field maps, so the mapper is handed the SigmaViewStore too.
    ``with_columns`` makes a field-map view keep only the mappings its table can
    carry, for the endpoints that render DDL.
    """
    from dfe_engine.api.deps import _registries
    from dfe_engine.sigma.source_mapper import SigmaSourceMapper

    source_registry = _registries.get("source")
    if source_registry is None:
        raise ProblemError(
            503,
            "SourceRegistry not configured - required for Sigma mappings",
            code="not_configured",
        )

    fieldmap_registry = _registries.get("fieldmap")
    return SigmaSourceMapper(
        source_registry=source_registry,
        registry=None,
        field_map_registry=fieldmap_registry,
        view_store=_view_store_or_none(request),
        columns_for=_table_columns_loader(request) if with_columns else None,
    )


def _view_build_error(exc: Exception) -> ProblemError:
    """The 400 a view render answers when the source's schema or field-map pin is invalid."""
    return ProblemError(400, str(exc), code="build_error")


def _source_not_found(source_name: str) -> ProblemError:
    return ProblemError(404, f"Source '{source_name}' not found", code="not_found")


# -- Endpoints -----------------------------------------------


@router.get(
    "/mappings/{source_name}",
    response_model=SourceMappingSummary,
    dependencies=[Depends(require_action(scopes_dict["sigma_read"]))],
)
def get_field_mappings(
    source_name: str,
    request: Request,
    user: CurrentUser,
) -> SourceMappingSummary:
    """Get Sigma field mappings for a source."""
    mapper = _get_source_mapper(request)
    try:
        mappings = mapper.get_field_mappings(source_name)
    except KeyError, FileNotFoundError, SourceNotFoundError:
        raise _source_not_found(source_name)
    except FieldMapError as exc:
        raise _view_build_error(exc) from exc
    items = [FieldMapping(sigma_field=k, column_name=v) for k, v in mappings.items()]
    return SourceMappingSummary(
        source_name=source_name,
        field_count=len(items),
        mappings=items,
    )


# -- View definition CRUD (Task A/B) -------------------------
#
# A stored, operator-editable Sigma view definition per source (gitcrud
# sigma_views, keyed by source name). Unlike the static field maps (real column
# -> Sigma field), a definition can also declare columns DERIVED FROM a path
# inside the source's _json payload - the meta schema only knows the fixed
# _timestamp_load / _org_id / _source / _raw / _json columns. The definition is
# the SSoT the generate action (POST below) renders DDL from. All governed by
# sigma:read (reads) / sigma:write (mutations). Gitops must be enabled (else 503).


@router.get("/views", response_model=Page[SigmaViewSummary], dependencies=[_READ])
def list_sigma_view_definitions(
    request: Request,
    user: CurrentUser,
    query: ListParams,
) -> Page[SigmaViewSummary]:
    """List the sources that have a stored Sigma view definition, paginated."""
    store = SigmaViewStore(_gitcrud(request), posture=_posture(request))
    items = [SigmaViewSummary(**row) for row in store.summaries()]
    return paginate(items, query)


@router.get("/views/{source_name}", response_model=SigmaViewDefinition, dependencies=[_READ])
def get_sigma_view_definition(
    source_name: str, request: Request, user: CurrentUser
) -> SigmaViewDefinition:
    """Get a source's stored Sigma view definition."""
    store = SigmaViewStore(_gitcrud(request), posture=_posture(request))
    try:
        return store.get(source_name)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"no sigma view for '{source_name}'", code="not_found") from exc


@router.put("/views/{source_name}", response_model=SigmaViewDefinition, dependencies=[_WRITE])
async def put_sigma_view_definition(
    source_name: str,
    body: SigmaViewWriteRequest,
    request: Request,
    response: Response,
    user: CurrentUser,
) -> SigmaViewDefinition:
    """Create or replace a source's Sigma view definition."""
    definition = SigmaViewDefinition(
        source_name=source_name,
        description=body.description,
        columns=body.columns,
        include_source_columns=body.include_source_columns,
    )
    store = SigmaViewStore(_gitcrud(request), posture=_posture(request))
    saved = await asyncio.to_thread(store.save, definition, user.user_id)
    audit_resource_change(user.user_id, "sigma_view", source_name, "updated")
    apply_routing_headers(response, store.writes.routing)
    return saved


@router.delete("/views/{source_name}", status_code=204, dependencies=[_WRITE])
async def delete_sigma_view_definition(
    source_name: str, request: Request, response: Response, user: CurrentUser
) -> None:
    """Delete a source's Sigma view definition."""
    store = SigmaViewStore(_gitcrud(request), posture=_posture(request))
    try:
        await asyncio.to_thread(store.delete, source_name, user.user_id)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"no sigma view for '{source_name}'", code="not_found") from exc
    audit_resource_change(user.user_id, "sigma_view", source_name, "deleted")
    apply_routing_headers(response, store.writes.routing)


# -- View DDL generation / preview ---------------------------


@router.post("/views/{source_name}", response_model=SigmaViewResult, dependencies=[_WRITE])
def generate_sigma_view(
    source_name: str,
    request: Request,
    user: CurrentUser,
    database: str | None = Query(
        None, description="Target database; defaults to the data database"
    ),
) -> SigmaViewResult:
    """Generate (preview) Sigma view DDL for a source.

    A stored view definition drives generation - including its JSON-derived
    columns - when one exists. Otherwise falls back to the static field maps via
    the source mapper, keeping only the mappings whose column the source's table
    carries. Returns the DDL string. Does NOT execute it against ClickHouse.

    Defaults to the data database, since that is where a propagated hunt reads
    the view from (``{source}_sigma``). An explicit ``database`` still overrides it.
    """
    target_db = database or request.app.state.settings.clickhouse.effective_data_database
    store = _view_store_or_none(request)
    if store is not None and store.exists(source_name):
        try:
            ddl = store.generate_ddl(source_name, db=target_db)
        except SigmaViewError as exc:
            raise ProblemError(422, str(exc), code="invalid_view") from exc
        return SigmaViewResult(source_name=source_name, ddl=ddl)

    mapper = _get_source_mapper(request, with_columns=True)
    try:
        ddl = mapper.generate_sigma_view(source_name, target_db)
    except KeyError, FileNotFoundError, SourceNotFoundError:
        raise _source_not_found(source_name)
    except SigmaViewError as exc:
        raise ProblemError(422, str(exc), code="invalid_view") from exc
    except (SchemaBuildError, SchemaLoadError, FieldMapError) as exc:
        raise _view_build_error(exc) from exc
    return SigmaViewResult(source_name=source_name, ddl=ddl)


@router.post("/views", response_model=list[SigmaViewResult], dependencies=[_WRITE])
def generate_all_sigma_views(
    request: Request,
    user: CurrentUser,
    database: str | None = Query(
        None, description="Target database; defaults to the data database"
    ),
    enabled_only: bool = Query(True, description="Only generate for enabled sources"),
) -> list[SigmaViewResult]:
    """Generate Sigma view DDL for all sources (stored definitions win over field maps).

    Defaults to the data database, since that is where a propagated hunt reads
    the view from (``{source}_sigma``). An explicit ``database`` still overrides it.
    """
    target_db = database or request.app.state.settings.clickhouse.effective_data_database
    mapper = _get_source_mapper(request, with_columns=True)
    try:
        views = mapper.generate_all_sigma_views(target_db, enabled_only=enabled_only)
    except (SchemaBuildError, SchemaLoadError, FieldMapError, SigmaViewError) as exc:
        raise _view_build_error(exc) from exc
    return [SigmaViewResult(source_name=src, ddl=ddl) for src, ddl in views.items()]


@router.get(
    "/logsource",
    response_model=Page[LogsourceMatch],
    dependencies=[Depends(require_action(scopes_dict["sigma_read"]))],
)
def find_sources_for_logsource(
    query: ListParams,
    request: Request,
    user: CurrentUser,
    product: str | None = Query(None, description="Sigma logsource product (e.g. windows, aws)"),
    category: str | None = Query(
        None, description="Sigma logsource category (e.g. process_creation)"
    ),
    service: str | None = Query(
        None, description="Sigma logsource service (e.g. sysmon, security)"
    ),
) -> Page[LogsourceMatch]:
    """Find sources matching a Sigma logsource selector."""
    mapper = _get_source_mapper(request)
    sources = mapper.get_sources_for_logsource(
        product=product or "",
        category=category or "",
        service=service or "",
    )
    return paginate(
        [
            LogsourceMatch(
                source=s.source,
                display_name=getattr(s, "display_name", "") or "",
            )
            for s in sources
        ],
        query,
        bound={"product": product, "category": category, "service": service},
    )


# == Sigma rule catalogue: providers + id-keyed CRUD store + selection ==========
#
# A pluggable provider fetches external sigma rules (SigmaHQ git repo default,
# Valhalla, a local import dir) which UPSERT by id into ONE gitcrud-backed
# catalogue. A separate selection list is the meta-level "which rules to
# implement". All governed by sigma:read (reads) / sigma:write (mutations).


# -- Models --------------------------------------------------


class SyncReportModel(ReviewFields):
    """Counts from a provider sync into the catalogue, and whether its import awaits review."""

    source: str
    total: int
    added: int
    updated: int
    skipped: int
    merged: int
    committed: bool
    commit_sha: str | None = None
    warnings: list[str] = Field(default_factory=list)


class SyncResponse(BaseModel):
    """Submit/poll envelope for a provider sync (submit -> poll, like the sampler)."""

    task_id: str = Field(description="Task ID; poll via GET /sigma/syncs/{task_id}")
    status: TaskStatus
    report: SyncReportModel | None = Field(default=None, description="Present once completed")
    error: str | None = Field(default=None, description="Present on failure")


class CatalogRuleSummary(BaseModel):
    """A catalogue row (no detection payload) for the paginated list."""

    id: str
    title: str = ""
    origin: str = ""
    upstream_modified: str | None = None
    local_edited: bool = False
    drift: bool = False
    selected: bool = False


class CatalogRuleDetail(BaseModel):
    """A full stored rule: normalised content + provenance + selection state."""

    id: str
    title: str = ""
    rule: dict[str, Any] = Field(default_factory=dict)
    provenance: dict[str, Any] = Field(default_factory=dict)
    selected: bool = False


class RuleEditRequest(BaseModel):
    """Operator edit of a rule's content (marks it locally edited -> survives re-import)."""

    rule: dict[str, Any]
    title: str | None = None


class SelectionResponse(BaseModel):
    """The curated selection list (rule ids)."""

    rules: list[str] = Field(default_factory=list)


# -- Store / provider dependencies ---------------------------


def _gitcrud(request: Request) -> GitCrud:
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None:
        raise ProblemError(503, "gitops is not enabled", code="not_configured")
    return gc


def _catalog(request: Request) -> SigmaCatalogStore:
    return SigmaCatalogStore(_gitcrud(request), posture=_posture(request))


def _selection_store(request: Request) -> SigmaSelectionStore:
    return SigmaSelectionStore(_gitcrud(request), posture=_posture(request))


def _provider_store(request: Request) -> SigmaProviderStore:
    return SigmaProviderStore(_gitcrud(request), posture=_posture(request))


def _task_manager(request: Request) -> TaskManager:
    return request.app.state.task_manager


def _sigma_work_dir(request: Request) -> Path:
    """Persistent git-clone cache root for git-repo providers."""
    settings = request.app.state.settings
    base = getattr(settings, "config_dir", "") or ""
    if base:
        return Path(base) / ".sigma-cache"
    import tempfile

    return Path(tempfile.gettempdir()) / "dfe-sigma-cache"


def _make_provider(request: Request, config: ProviderConfig):
    secrets = getattr(request.app.state, "dfe_secrets", None)
    # A rules repo is not the operator's forge, so it takes the profile and no connection's exception.
    tls = OutboundTls(request.app.state.settings.crypto_profile)
    return build_provider(config, secrets=secrets, work_dir=_sigma_work_dir(request), tls=tls)


def _confine_provider_url(url: str, field: str) -> None:
    """Confine a provider's outbound URL, held to ``DFE_ENGINE_SIGMA_ALLOWED_HOSTS`` when that is set."""
    import os

    allowed = {
        host.strip().lower()
        for host in os.environ.get("DFE_ENGINE_SIGMA_ALLOWED_HOSTS", "").split(",")
        if host.strip()
    }
    confine_outbound_url(url, field, allowed_hosts=allowed)


_PROVIDER_SECRET_PREFIX = "sigma/"


def _confine_secret_path(secret_path: str) -> None:
    """Refuse a provider secret outside ``sigma/``, since the store also holds the engine's own keys.

    Raises:
        ProblemError: 422 ``secret_path_escape`` for any path outside the prefix.
    """
    parts = PurePosixPath(secret_path).parts
    if not secret_path.startswith(_PROVIDER_SECRET_PREFIX) or ".." in parts or len(parts) < 2:
        raise ProblemError(
            422,
            f"auth.secret_path must name a secret under {_PROVIDER_SECRET_PREFIX}",
            code="secret_path_escape",
        )


def _validate_provider_reach(request: Request, config: ProviderConfig) -> None:
    """Confine a provider's reach at register and update time.

    Defence in depth (S1) on top of the sigma:admin gate and the ProviderConfig
    file:// reject.

    - local_files ``directory`` MUST resolve UNDER the engine config dir, so a
      provider cannot read arbitrary server files.
    - a git_repo ``url`` and a valhalla ``base_url`` are confined by
      :func:`_confine_provider_url` (http(s), no loopback/link-local/metadata host,
      and the ``DFE_ENGINE_SIGMA_ALLOWED_HOSTS`` allowlist when set).
    - a git_repo ``subdir`` must be a relative path with no ``..``, so a scan stays in the clone.
    - ``auth.secret_path`` must sit under ``sigma/``, so a provider cannot send
      another secret, such as the JWT signing key, to the host it names.
    """
    if config.auth.secret_path:
        _confine_secret_path(config.auth.secret_path)
    if config.kind == ProviderKind.LOCAL_FILES:
        directory = str(config.options.get("directory", "")).strip()
        if directory:
            base = Path(getattr(request.app.state.settings, "config_dir", "") or "config").resolve()
            raw = Path(directory)
            target = raw.resolve() if raw.is_absolute() else (base / raw).resolve()
            if directory.startswith("~") or not target.is_relative_to(base):
                raise ProblemError(
                    422, f"local_files directory must resolve under {base}", code="path_escape"
                )
    elif config.kind == ProviderKind.GIT_REPO:
        _confine_provider_url(str(config.options.get("url", "")), "git url")
        subdir = PurePosixPath(str(config.options.get("subdir", "")).strip())
        if subdir.is_absolute() or ".." in subdir.parts:
            raise ProblemError(
                422, "git subdir must be a path inside the repository", code="path_escape"
            )
    elif config.kind == ProviderKind.VALHALLA:
        base_url = str(config.options.get("base_url", "")).strip()
        if base_url:  # empty -> the provider's built-in Nextron API default (safe)
            _confine_provider_url(base_url, "valhalla base_url")


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ProblemError(400, "since must be ISO 8601", code="bad_since") from exc


def _sync_response(info: TaskInfo) -> SyncResponse:
    report = None
    if info.status == TaskStatus.COMPLETED and isinstance(info.result, dict):
        report = SyncReportModel.model_validate(info.result)
    return SyncResponse(task_id=info.id, status=info.status, report=report, error=info.error)


def _detail(doc: dict[str, Any], selected: bool) -> CatalogRuleDetail:
    return CatalogRuleDetail(
        id=str(doc.get("id", "")),
        title=doc.get("title", "") or "",
        rule=doc.get("rule", {}) or {},
        provenance=doc.get("provenance", {}) or {},
        selected=selected,
    )


async def _run_sync(provider, catalog, actor, since, *, task) -> dict[str, Any]:
    """TaskManager coroutine: fetch from the provider and upsert into the catalogue."""
    report = await sync_provider(provider, catalog, actor, since=since)
    return report.as_dict()


# -- Provider CRUD -------------------------------------------


@router.get("/providers", response_model=Page[ProviderConfig], dependencies=[_READ])
def list_providers(query: ListParams, request: Request, user: CurrentUser) -> Page[ProviderConfig]:
    """List provider configs (the built-in SigmaHQ default is present OOTB)."""
    return paginate(_provider_store(request).list_configs(), query)


@router.post("/providers", response_model=ProviderConfig, status_code=201, dependencies=[_ADMIN])
async def register_provider(
    body: ProviderConfig, request: Request, response: Response, user: CurrentUser
) -> ProviderConfig:
    """Register (or overwrite) a provider config."""
    await asyncio.to_thread(_validate_provider_reach, request, body)
    store = _provider_store(request)
    saved = await asyncio.to_thread(store.save_config, body, user.user_id)
    audit_resource_change(user.user_id, "sigma_provider", body.name, "registered")
    apply_routing_headers(response, store.writes.routing)
    return saved


@router.get("/providers/{name}", response_model=ProviderConfig, dependencies=[_READ])
def get_provider(name: str, request: Request, user: CurrentUser) -> ProviderConfig:
    """Get one provider config."""
    try:
        return _provider_store(request).get_config(name)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"provider '{name}' not found", code="not_found") from exc


@router.put("/providers/{name}", response_model=ProviderConfig, dependencies=[_ADMIN])
async def update_provider(
    name: str, body: ProviderConfig, request: Request, response: Response, user: CurrentUser
) -> ProviderConfig:
    """Update a provider config. The path name wins over the body name."""
    config = body.model_copy(update={"name": name})
    await asyncio.to_thread(_validate_provider_reach, request, config)
    store = _provider_store(request)
    saved = await asyncio.to_thread(store.save_config, config, user.user_id)
    audit_resource_change(user.user_id, "sigma_provider", name, "updated")
    apply_routing_headers(response, store.writes.routing)
    return saved


@router.post("/providers/{name}/enable", response_model=ProviderConfig, dependencies=[_WRITE])
async def enable_provider(
    name: str, request: Request, response: Response, user: CurrentUser
) -> ProviderConfig:
    """Enable a provider (polling budget applies)."""
    store = _provider_store(request)
    try:
        saved = await asyncio.to_thread(store.set_enabled, name, True, user.user_id)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"provider '{name}' not found", code="not_found") from exc
    audit_resource_change(user.user_id, "sigma_provider", name, "enabled")
    apply_routing_headers(response, store.writes.routing)
    return saved


@router.post("/providers/{name}/disable", response_model=ProviderConfig, dependencies=[_WRITE])
async def disable_provider(
    name: str, request: Request, response: Response, user: CurrentUser
) -> ProviderConfig:
    """Disable a provider (blocks scheduled polling, a manual sync is refused)."""
    store = _provider_store(request)
    try:
        saved = await asyncio.to_thread(store.set_enabled, name, False, user.user_id)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"provider '{name}' not found", code="not_found") from exc
    audit_resource_change(user.user_id, "sigma_provider", name, "disabled")
    apply_routing_headers(response, store.writes.routing)
    return saved


@router.delete("/providers/{name}", status_code=204, dependencies=[_ADMIN])
async def delete_provider(
    name: str, request: Request, response: Response, user: CurrentUser
) -> None:
    """Delete a stored provider config (a built-in default reverts to its default)."""
    store = _provider_store(request)
    try:
        await asyncio.to_thread(store.delete_config, name, user.user_id)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"provider '{name}' not found", code="not_found") from exc
    audit_resource_change(user.user_id, "sigma_provider", name, "deleted")
    apply_routing_headers(response, store.writes.routing)


# -- Provider sync (submit -> poll) --------------------------


@router.post("/providers/{name}/sync", response_model=SyncResponse, dependencies=[_WRITE])
async def sync_provider_endpoint(
    name: str,
    request: Request,
    user: CurrentUser,
    since: str | None = Query(None, description="Only import rules modified since (ISO 8601)"),
    wait: float = Query(10.0, ge=0, le=120, description="Seconds to block for inline completion"),
) -> SyncResponse:
    """Trigger a provider sync into the catalogue.

    Submitted to the task manager (a git-repo clone is long-running). Blocks up to
    ``wait`` seconds for inline completion, else returns ``pending`` - poll via
    GET /sigma/syncs/{task_id}.
    """
    store = _provider_store(request)
    try:
        config = store.get_config(name)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"provider '{name}' not found", code="not_found") from exc
    if not config.enabled:
        raise ProblemError(409, f"provider '{name}' is disabled", code="provider_disabled")
    since_dt = _parse_since(since)
    provider = _make_provider(request, config)
    catalog = _catalog(request)
    manager = _task_manager(request)
    info = manager.submit("sigma:sync", _run_sync, provider, catalog, user.user_id, since_dt)
    audit_resource_change(user.user_id, "sigma_provider", name, "synced")
    if wait > 0:
        info = await manager.await_terminal(info.id, wait) or info
    return _sync_response(info)


@router.get("/syncs/{task_id}", response_model=SyncResponse, dependencies=[_READ])
def get_sync(task_id: str, request: Request, user: CurrentUser) -> SyncResponse:
    """Poll a provider-sync task."""
    info = _task_manager(request).get(task_id)
    # Match the EXACT kind (mirroring GET /sigma/propagations). A startswith
    # 'sigma:' also let a 'sigma:propagate' task through, whose result dict then
    # failed SyncReportModel validation -> 500 instead of the 404 contract.
    if info is None or info.kind != "sigma:sync":
        raise ProblemError(404, "sync task not found", code="not_found")
    return _sync_response(info)


# -- Rule catalogue (paginated list / get / edit / adopt / delete) ----


@router.get("/catalogue", response_model=Page[CatalogRuleSummary], dependencies=[_READ])
def list_catalogue(
    request: Request,
    user: CurrentUser,
    query: ListParams,
    q: str | None = Query(None, description="Search id/title (case-insensitive)"),
    selected: bool | None = Query(None, description="Filter by selection state"),
) -> Page[CatalogRuleSummary]:
    """Paginated catalogue of stored sigma rules, marked with selection state."""
    catalog = _catalog(request)
    selected_ids = set(_selection_store(request).list_selected())
    rows = catalog.summaries()
    if q:
        ql = q.lower()
        rows = [r for r in rows if ql in r["id"].lower() or ql in (r["title"] or "").lower()]
    items: list[CatalogRuleSummary] = []
    for r in rows:
        is_sel = r["id"] in selected_ids
        if selected is not None and is_sel != selected:
            continue
        items.append(CatalogRuleSummary(**r, selected=is_sel))
    items.sort(key=lambda x: (x.title or x.id).lower())
    return paginate(items, query, bound={"q": q, "selected": selected})


@router.get("/catalogue/{rule_id}", response_model=CatalogRuleDetail, dependencies=[_READ])
def get_catalogue_rule(rule_id: str, request: Request, user: CurrentUser) -> CatalogRuleDetail:
    """Get one stored rule (full content + provenance)."""
    try:
        doc = _catalog(request).get_rule(rule_id)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"rule '{rule_id}' not found", code="not_found") from exc
    return _detail(doc, _selection_store(request).is_selected(rule_id))


@router.put("/catalogue/{rule_id}", response_model=CatalogRuleDetail, dependencies=[_WRITE])
async def edit_catalogue_rule(
    rule_id: str, body: RuleEditRequest, request: Request, response: Response, user: CurrentUser
) -> CatalogRuleDetail:
    """Edit a rule's content. Marks it locally edited so a re-import preserves it."""
    catalog = _catalog(request)
    try:
        doc = await asyncio.to_thread(
            catalog.edit_rule, rule_id, body.rule, user.user_id, title=body.title
        )
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"rule '{rule_id}' not found", code="not_found") from exc
    audit_resource_change(user.user_id, "sigma_rule", rule_id, "edited")
    apply_routing_headers(response, catalog.writes.routing)
    return _detail(doc, _selection_store(request).is_selected(rule_id))


@router.post("/catalogue/{rule_id}/adopt", response_model=CatalogRuleDetail, dependencies=[_WRITE])
async def adopt_catalogue_rule(
    rule_id: str, request: Request, response: Response, user: CurrentUser
) -> CatalogRuleDetail:
    """Detach a rule from upstream (pin its content, a re-import records drift only)."""
    catalog = _catalog(request)
    try:
        doc = await asyncio.to_thread(catalog.adopt_rule, rule_id, user.user_id)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"rule '{rule_id}' not found", code="not_found") from exc
    audit_resource_change(user.user_id, "sigma_rule", rule_id, "adopted")
    apply_routing_headers(response, catalog.writes.routing)
    return _detail(doc, _selection_store(request).is_selected(rule_id))


@router.delete("/catalogue/{rule_id}", status_code=204, dependencies=[_WRITE])
async def delete_catalogue_rule(
    rule_id: str, request: Request, response: Response, user: CurrentUser
) -> None:
    """Remove a rule from the catalogue."""
    catalog = _catalog(request)
    try:
        await asyncio.to_thread(catalog.delete_rule, rule_id, user.user_id)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, f"rule '{rule_id}' not found", code="not_found") from exc
    audit_resource_change(user.user_id, "sigma_rule", rule_id, "deleted")
    apply_routing_headers(response, catalog.writes.routing)


# -- Selection CRUD (the meta-level "which rules to implement") -------


@router.get("/selected", response_model=SelectionResponse, dependencies=[_READ])
def list_selected(request: Request, user: CurrentUser) -> SelectionResponse:
    """List the ids of rules selected to implement."""
    return SelectionResponse(rules=_selection_store(request).list_selected())


@router.post("/catalogue/{rule_id}/select", response_model=SelectionResponse, dependencies=[_WRITE])
async def select_rule(
    rule_id: str, request: Request, response: Response, user: CurrentUser
) -> SelectionResponse:
    """Select a catalogued rule to implement."""
    if not _catalog(request).exists(rule_id):
        raise ProblemError(404, f"rule '{rule_id}' not in catalogue", code="not_found")
    store = _selection_store(request)
    await asyncio.to_thread(store.select, rule_id, user.user_id)
    audit_resource_change(user.user_id, "sigma_selection", rule_id, "selected")
    apply_routing_headers(response, store.writes.routing)
    return SelectionResponse(rules=store.list_selected())


@router.post(
    "/catalogue/{rule_id}/deselect", response_model=SelectionResponse, dependencies=[_WRITE]
)
async def deselect_rule(
    rule_id: str, request: Request, response: Response, user: CurrentUser
) -> SelectionResponse:
    """Deselect a rule (idempotent)."""
    store = _selection_store(request)
    await asyncio.to_thread(store.deselect, rule_id, user.user_id)
    audit_resource_change(user.user_id, "sigma_selection", rule_id, "deselected")
    apply_routing_headers(response, store.writes.routing)
    return SelectionResponse(rules=store.list_selected())


# == Propagation: selected sigma rules -> sigma-bound DFE rules + hunts ==========
#
# The final pipeline stage. POST /sigma/propagate GENERATES a DFE detection rule
# per (selected sigma rule x matching source), converting the sigma detection to a
# ClickHouse WHERE over the source's `{source}_sigma` view (5b), then binds each
# generated rule into a per-source hunt. It is a generator over the EXISTING rule +
# hunt registries (never a second CRUD). Drift is honoured: a binding derived from
# a locally-edited/drifted sigma rule - or one hand-edited since generation - is
# reported skipped, not clobbered, unless force=true. Governed by sigma:read
# (reads) / sigma:write (propagate + delete). Gitops must be enabled (else 503).


# -- Models --------------------------------------------------


class PropagateRequest(BaseModel):
    """Options for a propagate run over the current sigma selection."""

    force: bool = Field(
        default=False,
        description="Regenerate even over drifted / hand-edited bindings (else skipped)",
    )
    create_hunts: bool = Field(
        default=True, description="Also bind each generated rule into a per-source hunt"
    )
    hunt_cron: str = Field(
        default="*/15 * * * *", description="Cron for a newly-created per-source hunt"
    )
    hunt_target_table: str = Field(
        default="detection", description="global_target_table_name for a new hunt"
    )
    hunt_customers: list[str] = Field(
        default_factory=list,
        description=(
            "Names of the registered orgs a new hunt reads (adjusted later via PUT "
            "/hunts). A new hunt naming none runs nothing until it names one."
        ),
    )

    @field_validator("hunt_target_table")
    @classmethod
    def _target_is_a_table_name(cls, value: str) -> str:
        # The hunt runner splices this into INSERT INTO, so it may only name a table.
        plain_table_name(value)
        return value


class PropagationReportModel(BaseModel):
    """Counts + ids from a propagate run."""

    total_selected: int = 0
    created: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    skipped_drifted: list[dict[str, Any]] = Field(default_factory=list)
    skipped_no_source: list[str] = Field(default_factory=list)
    failed: list[dict[str, Any]] = Field(default_factory=list)
    hunts_touched: list[str] = Field(default_factory=list)
    stale_bindings: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Bindings left behind by a deselect (still firing until deleted)",
    )
    warnings: list[str] = Field(default_factory=list)
    error: str = Field(
        default="",
        description="Set when a write failed and the run stopped there: the report is what "
        "landed before it, with every review branch and PR already opened",
    )
    review_required: bool = Field(
        default=False,
        description="A generated rule or hunt was routed to a review branch, not to the "
        "branch the hunt runner syncs; nothing here runs until those branches merge",
    )
    review_branches: list[str] = Field(
        default_factory=list, description="Review branches the run's writes landed on"
    )
    pr_urls: list[str] = Field(
        default_factory=list, description="Review PRs opened for the run's writes"
    )


class PropagateResponse(BaseModel):
    """Submit/poll envelope for a propagate run (submit -> poll, like the sampler)."""

    task_id: str = Field(description="Task ID; poll via GET /sigma/propagations/{task_id}")
    status: TaskStatus
    report: PropagationReportModel | None = Field(
        default=None, description="Present once completed"
    )
    error: str | None = Field(default=None, description="Present on failure")


class BindingSummary(BaseModel):
    """A generated sigma-bound rule with its live drift state."""

    rule_id: str
    sigma_rule_id: str
    display_name: str = ""
    source: str = ""
    source_table: str = ""
    severity: str = "medium"
    hunts: list[str] = Field(default_factory=list)
    hand_edited: bool = False
    orphaned: bool = False
    selected: bool = True
    stale: bool = False
    drift: bool = False


# -- Dependencies --------------------------------------------


def _propagator(
    request: Request,
    rules: RuleReg,
    hunts: HuntConfigReg,
    actor: str,
) -> SigmaPropagator:
    """Assemble the SigmaPropagator from the sigma stores + rule/hunt registries.

    The source mapper is handed the SigmaViewStore too, so logsource->source
    binding sees the same sources the view generation does. Raises 503 (via the
    _gitcrud / _get_source_mapper / RuleReg / HuntConfigReg deps) when a required
    store is unconfigured.
    """
    return SigmaPropagator(
        catalog=_catalog(request),
        selection=_selection_store(request),
        source_mapper=_get_source_mapper(request),
        rule_registry=rules,
        hunt_registry=hunts,
        actor=actor,
        database=request.app.state.settings.clickhouse.effective_data_database,
        orgs=registered_orgs(request),
    )


def _hold_results_tables(
    requested: str,
    propagator: SigmaPropagator,
    rules_dir: Any,
    settings: Any,
    may_read: Callable[[str], bool],
) -> None:
    """Refuse a run writing to a results table the runner can't, and give each other its row policy.

    A new hunt writes to ``requested``, and a stored one to the table it names and to each
    its rules name. An unqualified name is in the data database, where the
    ``{source}_sigma`` views are.

    Args:
        requested: The results table of a new hunt.
        propagator: The run.
        rules_dir: The directory the runner reads rule files from.
        settings: The engine settings.
        may_read: Whether the caller may read a stored hunt, by name.

    Raises:
        ProblemError: 422 ``invalid_target``, without the reason for a hunt the caller may
            not read.
    """
    service = service_from_settings(settings)
    checked = functools.cache(service.target_error)
    targets: dict[tuple[str, str], None] = {}
    refusals: list[str] = []
    new_hunt = {"global_target_table_name": requested}
    for name, hunt in {"": new_hunt, **propagator.stored_hunts()}.items():
        try:
            database, table = plain_table_name(
                str(hunt.get("global_target_table_name") or DETECTION_TABLE)
            )
            own = (database or settings.clickhouse.effective_data_database, table)
            written = {own: None} | hunt_targets(hunt, settings, rules_dir)
            reasons = [reason for target in written if (reason := checked(*target))]
        except ValueError as exc:
            written, reasons = {}, [str(exc)]
        if reasons and name and not may_read(name):
            reasons = [
                f"the runner can't write to a results table of the stored hunt {name}, and the "
                "reason is not shown because you may not read it"
            ]
        targets |= written
        refusals += reasons
    if refusals:
        detail = "; ".join(dict.fromkeys(refusals))
        raise ProblemError(422, f"Nothing propagated: {detail}", code=ErrorCode.INVALID_TARGET)
    service.fence_targets(targets)


async def _run_propagate(propagator: SigmaPropagator, options: PropagateRequest, *, task) -> dict:
    """TaskManager coroutine: run propagation off the event loop (blocking git I/O)."""
    try:
        report = await asyncio.to_thread(
            propagator.propagate,
            force=options.force,
            create_hunts=options.create_hunts,
            hunt_cron=options.hunt_cron,
            hunt_target_table=options.hunt_target_table,
            hunt_customers=options.hunt_customers,
        )
    except PropagationError as stopped:
        # The earlier writes already opened branches and PRs, so the report names them rather than the task failing blind.
        logger.error("sigma propagate stopped part way", error=stopped.report.error)
        return stopped.report.as_dict()
    return report.as_dict()


def _propagate_response(info: TaskInfo) -> PropagateResponse:
    report = None
    if info.status == TaskStatus.COMPLETED and isinstance(info.result, dict):
        report = PropagationReportModel.model_validate(info.result)
    return PropagateResponse(task_id=info.id, status=info.status, report=report, error=info.error)


def _apply_report_headers(response: Response, report: PropagationReportModel | None) -> None:
    """Carry a completed run's review state in the headers the hunt/rule writes use.

    A run that fanned out over several bindings opened several PRs, so the header
    names the first and the report body carries the rest.
    """
    if report is None:
        return
    set_review_headers(
        response,
        review_required=report.review_required,
        pr_url=report.pr_urls[0] if report.pr_urls else None,
    )


# -- Endpoints -----------------------------------------------


@router.post("/propagate", response_model=PropagateResponse, dependencies=[_WRITE])
async def propagate(
    request: Request,
    user: CurrentUser,
    rules: RuleReg,
    hunts: HuntConfigReg,
    settings: Settings,
    response: Response,
    body: PropagateRequest | None = None,
    wait: float = Query(30.0, ge=0, le=120, description="Seconds to block for inline completion"),
) -> PropagateResponse:
    """Generate sigma-bound DFE rules + hunts from the current selection.

    For each SELECTED sigma rule, converts its detection to a ClickHouse WHERE over
    the matching source's ``{source}_sigma`` view and stores a DFE rule (with a
    ``sigma_rule_id`` back-reference), then binds it into a per-source hunt. Drifted
    or hand-edited bindings are reported ``skipped_drifted`` unless ``force``.
    Submitted to the task manager. Blocks up to ``wait`` seconds for inline
    completion, else returns ``pending`` - poll via GET /sigma/propagations/{id}.

    A production+team run commits each generated rule and hunt to its own review
    branch rather than the branch the hunt runner syncs. The report carries every
    branch and PR, and ``X-DFE-Review-Required`` says so on a run that completed
    inline. 422 ``invalid_target`` when the runner can't write to ``hunt_target_table``, or
    to a results table of a stored hunt the run binds rules into.
    422 ``unknown_org`` when ``hunt_customers`` names no registered org, and 403
    ``org_not_granted`` when it names one the caller may not read.
    """
    options = body or PropagateRequest()
    refuse_unheld_orgs(request, user, scopes_dict["sigma_write"], options.hunt_customers)
    refuse_unknown_orgs(request, options.hunt_customers)
    propagator = _propagator(request, rules, hunts, user.user_id)
    if options.create_hunts:
        await asyncio.to_thread(
            _hold_results_tables,
            options.hunt_target_table,
            propagator,
            rules.directory,
            settings,
            functools.partial(may_read_resource, request, user, _gitcrud(request), HUNT_CLASS),
        )
    manager = _task_manager(request)
    info = manager.submit("sigma:propagate", _run_propagate, propagator, options)
    audit_resource_change(user.user_id, "sigma_propagation", "selection", "propagated")
    if wait > 0:
        info = await manager.await_terminal(info.id, wait) or info
    result = _propagate_response(info)
    _apply_report_headers(response, result.report)
    return result


@router.get("/propagations/{task_id}", response_model=PropagateResponse, dependencies=[_READ])
def get_propagation(
    task_id: str, request: Request, user: CurrentUser, response: Response
) -> PropagateResponse:
    """Poll a propagate task."""
    info = _task_manager(request).get(task_id)
    if info is None or info.kind != "sigma:propagate":
        raise ProblemError(404, "propagation task not found", code="not_found")
    result = _propagate_response(info)
    _apply_report_headers(response, result.report)
    return result


@router.get("/bindings", response_model=Page[BindingSummary], dependencies=[_READ])
async def list_bindings(
    request: Request,
    user: CurrentUser,
    rules: RuleReg,
    hunts: HuntConfigReg,
    query: ListParams,
    source: str | None = Query(None, description="Filter by source label"),
    drift: bool | None = Query(None, description="Filter by drift state"),
) -> Page[BindingSummary]:
    """Paginated list of the generated sigma-bound rules, with live drift state."""
    propagator = _propagator(request, rules, hunts, user.user_id)
    rows = await asyncio.to_thread(propagator.list_bindings)
    items = [BindingSummary(**row) for row in rows]
    if source is not None:
        items = [b for b in items if b.source == source]
    if drift is not None:
        items = [b for b in items if b.drift == drift]
    items.sort(key=lambda b: b.rule_id)
    return paginate(items, query, bound={"source": source, "drift": drift})


@router.get("/bindings/{rule_id}", response_model=BindingSummary, dependencies=[_READ])
async def get_binding(
    rule_id: str, request: Request, user: CurrentUser, rules: RuleReg, hunts: HuntConfigReg
) -> BindingSummary:
    """Get one generated sigma-bound rule (with live drift state)."""
    propagator = _propagator(request, rules, hunts, user.user_id)
    row = await asyncio.to_thread(propagator.get_binding, rule_id)
    if row is None:
        raise ProblemError(404, f"no sigma binding '{rule_id}'", code="not_found")
    return BindingSummary(**row)


@router.delete("/bindings/{rule_id}", status_code=204, dependencies=[_WRITE])
async def delete_binding(
    rule_id: str,
    request: Request,
    user: CurrentUser,
    rules: RuleReg,
    hunts: HuntConfigReg,
    response: Response,
) -> None:
    """Delete a generated binding (removes the rule and unlinks it from its hunt).

    A production+team delete is routed to a review branch, so the runner keeps
    compiling the binding until that branch is merged; ``X-DFE-Review-Required``
    says so.
    """
    propagator = _propagator(request, rules, hunts, user.user_id)
    routing = await asyncio.to_thread(propagator.delete_binding, rule_id)
    if routing is None:
        raise ProblemError(404, f"no sigma binding '{rule_id}'", code="not_found")
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    audit_resource_change(user.user_id, "sigma_binding", rule_id, "deleted")
