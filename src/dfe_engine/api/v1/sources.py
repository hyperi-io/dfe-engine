"""Sources router -- CRUD, pagination, search, sort, bulk operations.

GET    /api/v1/sources                  -> Paginated source list
POST   /api/v1/sources                  -> Create source
GET    /api/v1/sources/catalogue        -> The sources DFE ships ready to create, omitting stored ones unless asked
GET    /api/v1/sources/catalogue-tags   -> The directories under catalogue/ that hold those sources
GET    /api/v1/sources/reserved-names   -> The table names a source may not take
POST   /api/v1/sources/from-catalogue   -> Create sources from catalogue entries
GET    /api/v1/sources/{name}           -> Get source details
GET    /api/v1/sources/{name}/flow      -> The stages its records travel, resolved
GET    /api/v1/sources/{name}/export    -> One version as a portable bundle
POST   /api/v1/sources/import           -> Apply a bundle from another deployment
GET    /api/v1/sources/{name}/versions/{version}  -> Get one version snapshot
GET    /api/v1/sources/{name}/columns   -> Composed schema columns for a version
POST   /api/v1/sources/{name}/build     -> Build DDL from a version snapshot
POST   /api/v1/sources/{name}/plan      -> Dry-run deploy plan (not persisted)
POST   /api/v1/sources/{name}/deploy    -> Deploy version to ClickHouse
PUT    /api/v1/sources/{name}           -> Update source
PATCH  /api/v1/sources/{name}           -> Enable or disable source
DELETE /api/v1/sources/{name}           -> Delete source
POST   /api/v1/sources/bulk             -> Bulk enable/disable/dormant/delete/deploy
POST   /api/v1/sources/seed             -> Seed built-in defaults
POST   /api/v1/sources/reconcile-apps   -> Bring the derived app state into step with the sources

Every write that changes what the apps must do -- a deploy, a state change, a
delete, an edit -- ends by reconciling the deploy repo: the receiver and loader
routing blocks are recompiled, and a fetcher-based source gains or loses its
fetcher instance. The reconcile never fails the source write. Its outcome is
reported, and ``reconcile-apps`` retries it.

The reconcile also deletes the ``_load`` topic a dropped transform left, once its
transform instance was already gone before the pass, the transform's consumer
group has no live member, and nothing on the topic is unread.

A deploy also points HyperDX at the table it just made, and a delete takes that
source away again. Like the reconcile, neither ever fails the source write.
"""

import asyncio
import contextlib
import functools
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NamedTuple, NoReturn

from dfe_schemas.clickhouse import PlatformProbe, ReplicationNotConfiguredError
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from ruamel.yaml import YAMLError
from scalo.api import (
    DryRun,
    GetView,
    ListParams,
    ListQuery,
    McpHints,
    Page,
    ProblemError,
    View,
    filter_by_search,
    list_query,
    paginate,
    scalo_extra,
    sort_by_order,
)
from scalo.api import FieldError as ProblemFieldError
from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.api.deps import (
    ClickHouseClient,
    CurrentUser,
    SchemaReg,
    Settings,
    SourceReg,
    check_action,
    get_field_map_registry_optional,
    get_interactive_clickhouse_client,
    get_source_registry_optional,
    held_org_names,
    refuse_unknown_orgs,
    request_tenancy,
    require_action,
    require_own_org_action,
    source_bound_detail,
    ttl_settings,
    without_relay_reason,
)
from dfe_engine.api.errors import (
    ACCESS_RULES_NOT_APPLIED,
    FILE_UNREADABLE_MESSAGE,
    TOPICS_NOT_CREATED,
    ErrorCode,
    backend_failure,
    hide_backend_text,
    no_schema_error,
    raise_exchange_http,
    setting_refused,
)
from dfe_engine.api.middleware.console_reads import read_under_budget
from dfe_engine.api.review import (
    AWAITING_REVIEW,
    ReviewFields,
    review_fields,
    routing_audit_detail,
    set_review_headers,
)
from dfe_engine.api.task_manager import TaskCapacityError
from dfe_engine.api.v1.apps import (
    commit_overlay,
    metrics_unavailable,
    refresh_pushed,
    remove_overlay,
)
from dfe_engine.api.write_turn import WRITE_TURN, background_write_turn
from dfe_engine.appmgmt import (
    LOADER_COMPILER,
    TRANSFORM_COMPILER,
    MetricsUnavailableError,
    OperationalReader,
    appconfig,
    derived,
    instances,
)
from dfe_engine.appmgmt import catalogue as app_catalogue
from dfe_engine.appmgmt.appconfig import OverlayConflictError
from dfe_engine.appmgmt.contract import RefusedConfigError
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.models import AuthContext
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.exchange.models import SourceBundle, SourceImportResult
from dfe_engine.exchange.schemas import ExchangeError
from dfe_engine.exchange.sources import apply_source_bundle, build_source_bundle
from dfe_engine.gitcrud.engine import (
    ConcurrencyConflictError,
    UnreadableResourceError,
    load_fault,
)
from dfe_engine.gitcrud.routing import MergedReview, ReviewRouting
from dfe_engine.governance.ch.bootstrap import ch_admin_client
from dfe_engine.manifest import ManifestError
from dfe_engine.names import InvalidNameError
from dfe_engine.orgs.ingest_tokens import resync_bearer_tokens
from dfe_engine.schema.applier import SchemaApplyError, live_tables, table_exists
from dfe_engine.schema.core_schema import landing_table_name
from dfe_engine.schema.derived_registry import derived_reference_root
from dfe_engine.schema.lock import SchemaLockBusyError, SchemaLockError, ddl_lease
from dfe_engine.schema.plan import data_table_names
from dfe_engine.source import catalogue as source_catalogue_module
from dfe_engine.source.deployment import (
    DeployStatements,
    SchemaDeployResult,
    SettingsChange,
    SourceBuildArtifact,
    SourceDeployDocument,
    SourceDeploymentStore,
    SourcePlanArtifact,
    TtlChange,
    columns_added_for_table,
    ensure_build_artifact,
    execute_ddl,
    plan_deploy_statements,
    plan_from_build,
    previous_deployed_version_ids,
    run_source_build,
    settings_change_for_table,
    ttl_change_for_table,
)
from dfe_engine.source.external import (
    external_connection,
    external_group_lag,
    header_fields,
    sample_record,
)
from dfe_engine.source.flow import FlowError, SourceFlow, resolve_flow
from dfe_engine.source.models import (
    DEFAULT_LANDING_LABEL,
    EXTERNAL_ENGINE,
    Source,
    SourceState,
    SourceSummaryObject,
    SourceSummaryPage,
    SourceSummaryTree,
    SourceVersion,
    SourceVersionGetResponse,
    SourceWriteRequest,
    engine_registry,
    external_consumer_group,
    table_fingerprint,
)
from dfe_engine.source.registry import (
    SourceAliasConflictError,
    SourceChangedError,
    SourceCoreResourceError,
    SourceMatchConflictError,
    SourceNotFoundError,
    SourceReservedTableError,
    SourceRuleError,
    SourceUnreadableError,
    SourceValidationError,
)
from dfe_engine.source.site_writes import SourceBoundError, source_is_readable
from dfe_engine.source.type_registry import LOW_CARDINALITY, Cardinality, fold_cardinality
from dfe_engine.transport import SourceTransport
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, YamlValueError, yaml_parse_scope

router = APIRouter(prefix="/sources", tags=["Sources"], dependencies=[WRITE_TURN])

_CH_UNREADABLE = "ClickHouse could not be read; the engine log has the reason"


def _ch_unreadable(exc: Exception, source: str) -> ProblemError:
    """The 503 for a deploy or plan that could not read ClickHouse's state."""
    return backend_failure(
        503,
        "clickhouse_unavailable",
        _CH_UNREADABLE,
        exc,
        event="source deploy: ClickHouse unreadable",
        source=source,
    )


def _require_replication(probe: PlatformProbe, source: str) -> None:
    """Refuse a deploy to a server the schema phase would refuse, with dfe-schemas' reason.

    Raises:
        ProblemError: 503 ``clickhouse_not_replicated`` carrying the reason, which
            dfe-schemas composes and which names no host, or 503
            ``clickhouse_unavailable`` when the server could not be asked.
    """
    try:
        probe.require_replication()
    except ReplicationNotConfiguredError as exc:
        raise ProblemError(503, str(exc), code="clickhouse_not_replicated") from exc
    except Exception as exc:
        raise _ch_unreadable(exc, source) from exc


_INVALID_RULE: dict[int | str, dict[str, Any]] = {
    422: {
        "description": (
            "Refused, nothing written. The body failed validation (code validation_error), or "
            "the receiver would refuse the source's rule (code invalid_rule): rule_errors "
            "names each field at fault and, for when, the span the check stopped at"
        ),
    },
}


def invalid_rule_problem(exc: SourceRuleError) -> ProblemError:
    """The 422 for a source whose rule the receiver would refuse, each problem with its span."""
    return ProblemError(
        422,
        str(exc),
        code="invalid_rule",
        errors=[
            ProblemFieldError(
                field=problem.field, location="body", detail=problem.detail, code="invalid_rule"
            )
            for problem in exc.problems
        ],
        source=exc.source,
        rule_errors=[
            {
                "field": problem.field,
                "message": problem.detail,
                "span": None
                if problem.span is None
                else {"start": problem.span[0], "end": problem.span[1]},
            }
            for problem in exc.problems
        ],
    )


_CONFLICTS = (
    SourceChangedError,
    SourceCoreResourceError,
    SourceReservedTableError,
    SourceUnreadableError,
)


def _raise_save_validation_http(exc: SourceValidationError) -> NoReturn:
    """Map registry validation errors to HTTP responses (never 500)."""
    # 409, matching the core-resource guard's answer for roles, schemas and field maps.
    if isinstance(exc, _CONFLICTS):
        raise ProblemError(409, str(exc), code="conflict", source=exc.source) from exc
    if isinstance(exc, SourceMatchConflictError):
        raise ProblemError(
            409,
            str(exc),
            code="match_conflict",
            source=exc.source,
            conflicting_source=exc.conflicting_source,
            field=exc.field,
            value=exc.value,
        ) from exc
    if isinstance(exc, SourceAliasConflictError):
        raise ProblemError(
            409,
            str(exc),
            code="alias_conflict",
            source=exc.source,
            conflicting_source=exc.conflicting_source,
            profile=exc.profile,
            alias=exc.alias,
        ) from exc
    if isinstance(exc, SourceRuleError):
        raise invalid_rule_problem(exc) from exc
    raise ProblemError(422, str(exc), code="validation_error") from exc


def _failure_code(exc: Exception) -> str:
    """The code a bulk entry reports, so one refusal reads the same on either route.

    Ordered narrowest first: the two conflict errors both subclass
    ``SourceValidationError``.
    """
    if isinstance(exc, SourceBoundError):
        return "source_bound"
    if isinstance(exc, (*_CONFLICTS, SourceUnreadableError)):
        return "conflict"
    if isinstance(exc, SourceMatchConflictError):
        return "match_conflict"
    if isinstance(exc, SourceAliasConflictError):
        return "alias_conflict"
    if isinstance(exc, SourceRuleError):
        return "invalid_rule"
    if isinstance(exc, SourceNotFoundError):
        return "not_found"
    if isinstance(exc, InvalidNameError):
        return ErrorCode.INVALID_NAME
    if isinstance(exc, TaskCapacityError):
        return ErrorCode.TOO_MANY_TASKS
    if isinstance(exc, UnreadableResourceError | YAMLError | YamlValueError):
        return ErrorCode.FILE_UNREADABLE
    if isinstance(exc, SourceValidationError):
        return "validation_error"
    return "internal_error"


def _bound_failure(
    request: Request, user: AuthContext, name: str, exc: SourceBoundError
) -> dict[str, str]:
    """The bulk entry for *name*, with the code and text the single route answers *user*."""
    error = setting_refused(request, user, exc, event="source write refused")
    if error is None:
        told = source_bound_detail(request, user, exc)
        return {"source": name, "code": _failure_code(exc), "error": told}
    return {"source": name, "code": str(error.problem.code), "error": str(error)}


# -- Response models --


class SourceResponse(ReviewFields):
    """Legacy compact metadata after create/update (prefer full ``Source`` on write)."""

    source: str
    message: str = "ok"
    current: str = Field(..., description="Working version id after the operation")
    deployed_version: str | None = Field(
        default=None,
        description="Version deployed to runtime (null until first deploy)",
    )
    versions: list[str] = Field(..., description="All version ids on the source")
    apps_synced: list[str] = Field(
        default_factory=list,
        description="Deploy-repo writes made so the apps follow this change (service/instance: action)",
    )
    apps_sync_error: str | None = Field(
        default=None,
        description="Why the apps could not be brought into step; reconcile-apps retries it",
    )
    restart_required: list[str] = Field(
        default_factory=list,
        description=(
            "One command per app whose running process cannot take this change where "
            "it stands. Empty where every write was hot, or where a GitOps controller "
            "rolls the pod itself."
        ),
    )


def _apps_synced_field() -> Any:
    return Field(
        default_factory=list,
        description="Deploy-repo writes made so the apps follow this change (service/instance: action)",
    )


def _apps_sync_error_field() -> Any:
    return Field(
        default=None,
        description="Why the apps could not be brought into step; reconcile-apps retries it",
    )


def _apply_hints_field() -> Any:
    return Field(
        default_factory=list,
        description=(
            "One command per app the change leaves to apply where this deployment renders "
            "the app config itself, including taking away the container of an instance a "
            "source no longer has. Empty where a GitOps controller applies it."
        ),
    )


class SourceDeleteResponse(ReviewFields):
    """A deleted source, and what the apps now need to follow the delete."""

    source: str
    message: str = "deleted"
    apps_synced: list[str] = _apps_synced_field()
    apps_sync_error: str | None = _apps_sync_error_field()
    restart_required: list[str] = _apply_hints_field()


class SourceImportResponse(SourceImportResult):
    """A bundle applied, plus what the apps now need to follow it."""

    apps_synced: list[str] = Field(
        default_factory=list,
        description="Deploy-repo writes made so the apps follow the imported source",
    )
    apps_sync_error: str | None = Field(
        default=None,
        description="Why the apps could not be brought into step; reconcile-apps retries it",
    )
    restart_required: list[str] = Field(
        default_factory=list,
        description="One command per app whose running process cannot take this change in place",
    )


class AppsReconcileResponse(BaseModel):
    """What the reconcile wrote into the deploy repo."""

    changes: list[str] = Field(
        default_factory=list, description="Overlay writes made (service/instance: action)"
    )
    restart_required: list[str] = Field(
        default_factory=list,
        description=(
            "One command per app whose running process cannot take this change where it stands."
        ),
    )
    topics_removed: list[str] = Field(
        default_factory=list,
        description=(
            "Stranded _load topics deleted: no transform instance writing one was in "
            "the deploy repo before this pass, the transform's consumer group had no "
            "live member, and nothing on it was unread"
        ),
    )
    topics_pending_removal: list[str] = Field(
        default_factory=list,
        description=(
            "Stranded _load topics kept, because a transform instance writing one was "
            "in the deploy repo before this pass, the transform's consumer group has a "
            "live member or cannot be named, or a consumer group has records left on it"
        ),
    )


@dataclass(frozen=True, slots=True)
class AppsSync:
    """What bringing the apps into step with the sources did, and what it now needs."""

    changes: list[str]
    error: str | None = None
    restart_required: list[str] = field(default_factory=list)
    topics_removed: list[str] = field(default_factory=list)
    topics_pending_removal: list[str] = field(default_factory=list)
    # The bearer secrets matched the accepted credentials when this pass began.
    bearer_current: bool = False


def _source_response(
    source: Source,
    *,
    message: str,
    apps: AppsSync | None = None,
    routing: ReviewRouting | None = None,
) -> SourceResponse:
    synced = apps or AppsSync(changes=[])
    review = review_fields(routing)
    return SourceResponse(
        **review,
        source=source.source,
        message=AWAITING_REVIEW if review else message,
        current=source.current,
        deployed_version=source.deployed_version,
        versions=sorted(source.versions.keys()),
        apps_synced=synced.changes,
        apps_sync_error=synced.error,
        restart_required=synced.restart_required,
    )


def _one_per_app(hints: list[str]) -> list[str]:
    """The restart hints in the order first reported, with repeats dropped.

    Every write renders every app, so two overlays written in one reconcile can
    each report the same app. The caller runs one command per app.
    """
    return list(dict.fromkeys(hints))


def _refuse_unknown_fetched_org(request: Request, body: SourceWriteRequest) -> None:
    """Refuse a fetched or external source naming an org the registry does not hold.

    Raises:
        ProblemError: 422 ``unknown_org``.
    """
    pipeline = body.external or (
        body.transform if body.transform is not None and body.transform.is_external else None
    )
    named = [
        body.fetcher.org if body.fetcher is not None else None,
        pipeline.org if pipeline is not None else None,
    ]
    refuse_unknown_orgs(request, [org for org in named if org])


def _refusal_for(
    request: Request, user: Any, exc: OverlayConflictError | RefusedConfigError
) -> str:
    """Why an overlay was not written, as *user* may be told it."""
    if isinstance(exc, RefusedConfigError) or without_relay_reason(request, user, exc) is not None:
        return "an app overlay was not written; the engine log has the reason"
    return str(exc)


@yaml_parse_scope()
def reconcile_derived_apps(
    request: Request,
    user: Any,
    registry: Any,
    *,
    follows_review: MergedReview | None = None,
) -> AppsSync:
    """Apply what the sources and the orgs imply about the deployed apps. Never raises.

    Returns the writes made, why the reconcile could not complete when it did
    not, and the restart each app needs where this deployment renders its config
    files itself. A deployment without a deploy repo has nothing to reconcile.

    The writes skip their own render and the pass renders once at the end, on
    every exit, so each app is rendered once per pass rather than once per write.
    That one render finds every file the writes changed, so its hints cover them all.

    A stranded ``_load`` topic is judged on the transform instances the deploy
    repo carried BEFORE this pass's writes, so the pass that removes an instance
    never deletes the topic its still-running process may write.

    The receiver's bearer secrets are rewritten first, so the auth this pass compiles
    reads tokens that are there: a mirror Secret recreated empty is refilled here.

    The overlays are compiled from main, so they commit to main in production+team
    and never open a review. ``follows_review`` names the merged review that put the
    sources' change on main, and without one the commit cites main's head.
    """
    state = request.app.state
    bearer_current = False
    if getattr(state, "org_registry", None) is not None and hasattr(state, "dfe_secrets"):
        bearer_current = resync_bearer_tokens(
            state.org_registry, state.dfe_secrets, getattr(state, "bearer_mirror", None)
        )
    gc = getattr(state, "gitcrud", None)
    if gc is None:
        return AppsSync(changes=[], bearer_current=bearer_current)
    settings = request.app.state.settings
    done: list[str] = []
    hints: list[str] = []
    pushed: list[str] = []
    unrendered: list[str] = []
    refused: list[str] = []
    try:
        # Read before the plan, so an overlay changed since then answers a conflict.
        head = gc.head_revision()
        changes = derived.plan(
            gc,
            registry,
            settings,
            tenancy=request_tenancy(request),
            has_table=functools.partial(table_made, settings),
            problems=unrendered,
            names_credentials=held_org_names(request, user, scopes_dict["org_read"]) is None,
        )
        if follows_review is None and changes:
            follows_review = MergedReview("main", head[:12] if head else "unborn")
        transforms = transform_instances(gc)
        for change in changes:
            if change.action == "forget":
                head = derived.drop_parked(gc, change.app, user.user_id, head)
                done.append(change.describe())
                continue
            try:
                if change.action == "remove":
                    written = remove_overlay(
                        request,
                        user,
                        change.app,
                        if_match=head,
                        render=False,
                        follows_review=follows_review,
                        derived_change=change,
                    )
                else:
                    # No _enforce: compiled from the sources on main, so it commits to main.
                    written = commit_overlay(
                        request,
                        user,
                        change.app,
                        change.doc or {},
                        summary=change.summary,
                        if_match=head,
                        render=False,
                        follows_review=follows_review,
                    )
                    if written.changed and not written.review_required:
                        pushed.append(change.app.overlay_name)
                if not written.review_required:
                    head = written.commit_sha or head
                    # A restore held for review keeps its parked copy until the overlay lands.
                    if change.unpark and change.action != "remove":
                        head = derived.drop_parked(gc, change.app, user.user_id, head)
            except (OverlayConflictError, RefusedConfigError) as exc:
                # The deploy repo kept the overlay, so that app runs as it did.
                logger.warning(
                    "an app overlay was not written",
                    app=change.app.overlay_name,
                    reason=str(exc),
                )
                refused.append(_refusal_for(request, user, exc))
                continue
            done.append(change.describe())
    except (ProblemError, OverlayConflictError, ConcurrencyConflictError) as exc:
        logger.warning("apps not reconciled with the sources", error=str(exc))
        # The writes that did land still need their refresh and their config rendered.
        refresh_pushed(settings, pushed)
        hints += appconfig.render_and_report(gc, settings, unrendered)
        return AppsSync(
            changes=done,
            error="; ".join([*refused, str(exc), *unrendered]),
            restart_required=_one_per_app(hints),
            bearer_current=bearer_current,
        )
    except Exception as exc:
        # Anything but a ProblemError can be the deploy repo's own text.
        error = hide_backend_text(
            "the deploy repo could not be brought into step; the engine log has the reason",
            exc,
            event="apps not reconciled with the sources",
        )
        refresh_pushed(settings, pushed)
        hints += appconfig.render_and_report(gc, settings, unrendered)
        return AppsSync(
            changes=done,
            error="; ".join([*refused, error, *unrendered]),
            restart_required=_one_per_app(hints),
            bearer_current=bearer_current,
        )
    refresh_pushed(settings, pushed)
    # Re-rendered even when the reconcile wrote nothing: a source deploy changes
    # the loader's table map through the same overlay the plan found in step.
    hints += appconfig.render_and_report(gc, settings, unrendered)
    removed, pending = sweep_stranded_topics(registry, settings, transforms, actor=user.user_id)
    return AppsSync(
        changes=done,
        error="; ".join([*dict.fromkeys(refused), *unrendered]) or None,
        restart_required=_one_per_app(hints),
        topics_removed=removed,
        topics_pending_removal=pending,
        bearer_current=bearer_current,
    )


async def _sync_hyperdx_source(
    request: Request, source: Source, database: str, columns: list[str]
) -> tuple[int | None, str | None]:
    """Point HyperDX at the table this deploy just made. Never raises.

    Returns how many HyperDX teams now carry the source and, when nothing was
    written, why. A deployment without HyperDX has nothing to point at.
    """
    client = getattr(request.app.state, "hyperdx_client", None)
    if client is None:
        return None, None

    from dfe_engine.hyperdx.sources import ensure_dfe_source

    try:
        teams = await ensure_dfe_source(client, source=source, database=database, columns=columns)
    except Exception as exc:
        return None, hide_backend_text(
            "Search did not accept the source; the engine log has the reason",
            exc,
            event="HyperDX not pointed at the source",
            source=source.source,
        )
    if teams is None:
        return None, "Search did not accept the source; see the engine log"
    return len(teams), None


def _reconcile_hyperdx_sources(request: Request) -> None:
    """Have the engine's HyperDX registration send every deployed source again, from the stored deploys. Never raises."""
    registration = getattr(request.app.state, "engine_sources_registration", None)
    if registration is not None:
        registration.reconcile_soon()


async def _rebuild_all_sources(
    *, registry: Any, settings: Any, sources: list[str], state: Any
) -> None:
    """Rebuild the all_sources Merge table off the event loop after a write to *sources*. Never raises.

    One not rebuilt here is marked on the app's *state* for the next pass over main.
    """
    from dfe_engine.clickhouse.all_sources import try_rebuild_all_sources

    rebuilt = await run_blocking(
        functools.partial(
            try_rebuild_all_sources,
            changed=sources,
            load_sources=registry.get_all_sources,
            settings=settings,
        )
    )
    state.all_sources_stale = rebuilt is None


async def _register_hyperdx_all_sources(*, database: str, request: Request) -> None:
    """Point HyperDX at the all_sources Merge table on every team. Never raises."""
    client = getattr(request.app.state, "hyperdx_client", None)
    if client is None:
        return

    from dfe_engine.http_errors import describe_http_error
    from dfe_engine.hyperdx.engine_sources import register_all_sources

    try:
        await register_all_sources(client=client, database=database)
    except Exception as exc:
        logger.warning("HyperDX all_sources source not registered", **describe_http_error(exc=exc))


async def _remove_hyperdx_source(request: Request, name: str) -> bool:
    """Drop the HyperDX source for a DFE source that is going away. Never raises.

    Returns False where HyperDX may still hold it, and True where it does not or
    the deployment has no HyperDX.
    """
    client = getattr(request.app.state, "hyperdx_client", None)
    if client is None:
        return True

    from dfe_engine.hyperdx.sources import remove_source

    try:
        return await remove_source(client, name=name)
    except Exception as exc:
        logger.warning("HyperDX source not removed", source=name, error=str(exc))
        return False


def _resolve_source(name: str, registry: Any) -> Source:
    """One source, or 404."""
    try:
        return registry.get_source(name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source {name!r} not found", code="not_found") from None


def _landing_table(source: Source) -> tuple[str, bool]:
    """The table this source's records land in, and whether that is the shared default.

    The loader takes the table from the ``_source`` label the producer stamped,
    and the ``source_to_table`` map the compile emits is the identity - so the
    table IS the landing label. A fetcher pushing to the main topic therefore
    lands in the platform's landing table rather than in one of its own name.
    """
    label = source.landing_label()
    return label, label == DEFAULT_LANDING_LABEL


def _deployed_loaders(request: Request) -> list[str]:
    """The OTel service names of the deployed instances that count records per table.

    Read from the manifest's routing compiler rather than from an app name, so an
    org that renames or replaces the loading stage is measured just the same.
    """
    gc = getattr(request.app.state, "gitcrud", None)
    if gc is None:
        return []
    settings = request.app.state.settings
    return [
        appconfig.reporting_name(i, settings)
        for i in instances.instances_routed_by(gc, LOADER_COMPILER)
    ]


class SourceEnabledPatchRequest(BaseModel):
    """Partial update for source lifecycle state only.

    Send ``state`` for the tri-state (active | dormant | disabled), or the
    compat boolean ``enabled`` (True -> active, False -> disabled). ``state``
    wins when both are sent.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = Field(
        default=None,
        description="Compat boolean lifecycle (True -> active, False -> disabled)",
    )
    state: SourceState | None = Field(
        default=None,
        description="Tri-state lifecycle (active | dormant | disabled); wins over enabled",
    )

    @model_validator(mode="after")
    def _require_one(self) -> SourceEnabledPatchRequest:
        if self.state is None and self.enabled is None:
            raise ValueError("Send 'state' or 'enabled'")
        return self

    def target_state(self) -> SourceState:
        """The tri-state this patch requests."""
        if self.state is not None:
            return self.state
        return "active" if self.enabled else "disabled"


class BulkActionItem(BaseModel):
    """One source in a bulk request."""

    source: str = Field(description="Source name (_source label)")
    version: str | None = Field(
        default=None,
        description=(
            "Deploy only: version id to deploy. Omitted uses the working current. "
            "Ignored for enable/disable/dormant/delete."
        ),
    )


class BulkActionRequest(BaseModel):
    """Bulk operation on multiple sources."""

    action: str = Field(
        description="Action: enable, disable, dormant, delete, deploy",
    )
    sources: list[BulkActionItem] = Field(
        min_length=1,
        description="Sources to act on. Plain name strings are accepted.",
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Deploy only: plan/validate DDL without applying it. "
            "True with any other action is refused with 422."
        ),
    )

    @field_validator("sources", mode="before")
    @classmethod
    def _coerce_source_names(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [{"source": item} if isinstance(item, str) else item for item in value]

    @model_validator(mode="after")
    def _one_entry_per_source(self) -> BulkActionRequest:
        """Act on each source once, and refuse a deploy that names one source at two versions."""
        versions: dict[str, str | None] = {}
        unique: list[BulkActionItem] = []
        for item in self.sources:
            if item.source not in versions:
                versions[item.source] = item.version
                unique.append(item)
            elif self.action == "deploy" and versions[item.source] != item.version:
                raise ValueError(f"source {item.source!r} is listed with two versions")
        self.sources = unique
        return self

    @model_validator(mode="after")
    def _dry_run_is_for_deploy(self) -> BulkActionRequest:
        if self.dry_run and self.action != "deploy":
            raise ValueError("dry_run is for the deploy action only")
        return self


class BulkDeployTask(BaseModel):
    """One accepted deploy submitted as a background task."""

    source: str
    version: str | None = Field(
        default=None,
        description="Version requested; null means the working current at task start",
    )
    operation: str = Field(description="The operation to poll, such as operations/7f3a")
    kind: str = Field(default="source:deploy", description="Task kind")


class BulkActionResponse(ReviewFields):
    """Result of a bulk operation."""

    action: str
    succeeded: list[str] = Field(default_factory=list)
    awaiting_review: list[str] = Field(
        default_factory=list,
        description=(
            "Sources whose write went to a review branch: main still carries them as "
            "they were, so nothing else was done for them. For a deploy, the sources "
            "whose task sends its record to review, and the task's result names the branch"
        ),
    )
    failed: list[dict[str, str]] = Field(
        default_factory=list,
        description=(
            "One entry per source left untouched: its name, the same code the "
            "single-source route answers with, and the message"
        ),
    )
    deployments: list[BulkDeployTask] = Field(
        default_factory=list,
        description=(
            "Deploy only: one ``source:deploy`` task per accepted source. "
            "Poll each at GET /api/v1/<operation>."
        ),
    )
    apps_synced: list[str] = _apps_synced_field()
    apps_sync_error: str | None = _apps_sync_error_field()
    restart_required: list[str] = _apply_hints_field()


class SeedResponse(BaseModel):
    """Result of seeding built-in sources."""

    seeded: int = Field(description="Number of sources seeded")


class TableEngineObject(BaseModel):
    """One table engine a source may select, as the console offers it."""

    name: str = Field(description="MergeTree-family variant, e.g. ReplacingMergeTree")
    description: str = Field(description="What the engine does with rows")
    arguments: Literal["none", "optional", "required"] = Field(
        description="Whether the variant takes arguments inside its parentheses"
    )
    argument_hint: str = Field(
        description="What goes inside the parentheses; empty when arguments is none"
    )


class CatalogueTagObject(BaseModel):
    """One directory under the catalogue that holds source files."""

    id: str = Field(
        description="The directory name, which is the tag key. untagged is the files that sit "
        "in the catalogue root rather than in a directory"
    )
    name: str = Field(description="The name the console shows, from the tag dictionary")
    description: str = Field(description="What this tag groups, from the tag dictionary")


class CatalogueEntryObject(BaseModel):
    """One source DFE ships ready to create, as the console lists it."""

    name: str = Field(description="The source name the entry creates, and its catalogue key")
    display_name: str | None = Field(default=None, description="Human-readable display name")
    description: str | None = Field(default=None, description="What the source carries")
    package: str = Field(description="Vendor integration package it came from")
    data_stream: str = Field(description="Data stream within that package")
    dataset: str = Field(description="package.data_stream")
    datasets: list[str] = Field(
        description=(
            "Every dataset the source takes, dataset alone unless the entry lists some. A Beats "
            "event carries it in data_stream.dataset (Elastic Agent) or event.dataset (plain "
            "Filebeat), and hyperi-agent in _tags.hyperi.dataset, the hyperi_dataset OTLP "
            "attribute or the syslog msgid"
        )
    )
    intakes: list[str] = Field(description="Ways this source's data can reach the platform")
    default_intake: source_catalogue_module.CatalogueIntake = Field(
        description="The first of "
        f"{', '.join(source_catalogue_module.DEFAULT_ORIGIN_ORDER)} the entry lists, and the "
        "one runnable is about. A create that names no intake takes every one the entry lists, "
        "or fetcher alone where it is one"
    )
    has_schema: bool = Field(
        description="Whether the entry binds a table schema. A fetcher intake without one is "
        "refused on create (422), because a fetcher on its own topic needs one"
    )
    engine: str | None = Field(
        default=None, description="The transform engine the source runs, e.g. elastic"
    )
    variant: str | None = Field(
        default=None, description="The variant a create runs when it names none"
    )
    variants: list[str] = Field(
        default_factory=list, description="Every variant the entry compiles to, the default first"
    )
    availability: source_catalogue_module.Availability = Field(
        description="Whether the deployed transform ships the default variant, read off its "
        "mounted contract: available, missing_variant (a create is refused with 409), or "
        "unknown (no contract is mounted or it is unreadable, and a create is allowed)"
    )
    availability_reason: str = Field(description="Why availability says what it does")
    runnable: bool = Field(
        description="Whether this deployment can run a create on the default intake. False "
        "when the source needs a per-source app (a fetcher or a transform) and the "
        "deployment runs on gRPC, which a create would refuse"
    )
    runnable_reason: str = Field(description="Why runnable is false; empty when it is true")
    runnable_intakes: list[str] = Field(
        description="The intakes of this entry a create can run here, a subset of intakes"
    )


class CatalogueSourceItem(BaseModel):
    """One catalogue entry to compile into a source."""

    model_config = ConfigDict(extra="forbid")

    entry: str = Field(min_length=1, description="Catalogue entry name")
    intake: source_catalogue_module.CatalogueIntake | None = Field(
        default=None,
        description="The one way this source's data arrives. Omit it to take every intake the "
        "entry lists, or fetcher alone where it is one",
    )
    name: str | None = Field(
        default=None,
        description="Source name, the entry's own name when omitted",
    )
    variant: str | None = Field(
        default=None,
        description="The full name of one of the entry's variants, the first when omitted",
    )
    transport: SourceTransport | None = Field(
        default=None,
        description="bus or direct; omitted takes the deployment default",
    )
    archive: bool = Field(
        default=False,
        description="Keep the raw record as it arrived; needs the bus transport",
    )


class CatalogueSourcesRequest(BaseModel):
    """The catalogue entries to turn into sources, in one request."""

    model_config = ConfigDict(extra="forbid")

    entries: list[CatalogueSourceItem] = Field(
        min_length=1,
        max_length=50,
        description="Entries to create, in the order given. At most 50.",
    )


class CatalogueCreatedSource(BaseModel):
    """One source stored from a catalogue entry."""

    entry: str = Field(description="Catalogue entry this source was compiled from")
    source: str
    current: str = Field(description="Working version id after the create")
    deployed_version: str | None = Field(
        default=None,
        description="Version deployed to runtime (null until first deploy)",
    )
    versions: list[str] = Field(description="All version ids on the source")


class CatalogueSourceFailure(BaseModel):
    """One catalogue entry that was not stored, and why."""

    entry: str
    source: str = Field(default="", description="Source name, once the entry compiled that far")
    code: str
    message: str


class CatalogueSourcesResponse(ReviewFields):
    """What creating the requested catalogue entries did.

    ``created`` is what was stored. ``failed`` is what was left unstored. A later
    entry failing does not remove an earlier one. The apps are reconciled once,
    for everything that was stored.
    """

    created: list[CatalogueCreatedSource]
    failed: list[CatalogueSourceFailure]
    awaiting_review: list[str] = Field(
        default_factory=list,
        description="Sources whose create went to a review branch, so main does not carry them yet",
    )
    apps_synced: list[str] = _apps_synced_field()
    apps_sync_error: str | None = _apps_sync_error_field()
    restart_required: list[str] = _apply_hints_field()


class SchemaColumn(BaseModel):
    """A column in a composed source schema (API response)."""

    name: str
    type: str
    use_case: str = ""
    attribute: list[str] | None = None
    cardinality: Cardinality | None = Field(
        default=None,
        description="How many distinct values the column holds, as declared. A column holding the retired lowcardinality attribute reads as low. Absent means unknown.",
    )
    description: str = ""


class DDLResult(BaseModel):
    """Generated DDL output."""

    source_name: str
    create_table: str = Field(description="CREATE TABLE DDL")
    views: dict[str, str] = Field(default_factory=dict, description="View name -> DDL")


class SchemaBuildResult(BaseModel):
    """Result of building a schema from a source."""

    source_name: str
    version: str = ""
    columns: list[SchemaColumn]
    ddl: DDLResult | None = None
    validation_errors: list[str] = Field(default_factory=list)
    built_at: str | None = Field(
        default=None,
        description="When the build was persisted (source-builds); omitted on live-only builds",
    )
    column_count: int | None = Field(
        default=None,
        description="Column count at build time when columns are not included in the payload",
    )


class SourcePlanResponse(BaseModel):
    """Dry-run ClickHouse deploy plan for a source version."""

    source_name: str
    version: str
    planned_at: str
    table_exists: bool = False
    validation_errors: list[str] = Field(default_factory=list)
    statements: list[str] = Field(default_factory=list)
    ddl: DDLResult | None = None
    ready: bool = False
    ready_reason: str | None = Field(
        default=None,
        description="Why the plan is or is not ready to deploy",
    )
    ttl_change: TtlChange | None = Field(
        default=None,
        description=(
            "The TTL move among the statements, on a table that already exists; "
            "null when the TTL does not move"
        ),
    )


class SourceVersionDetail(SourceVersion):
    """Source version snapshot plus persisted build/deploy payloads."""

    source_build: SchemaBuildResult | None = Field(
        default=None,
        description="Last schema build for this version (source-builds)",
    )
    source_deployment: SchemaDeployResult | None = Field(
        default=None,
        description="Last deploy run for this version (source-deploys)",
    )


class HeaderFieldModel(BaseModel):
    """One common header field, and what setting it buys."""

    field: str
    when_missing: str = Field(description="What the loader does when the record leaves it out")
    when_set: str = Field(description="What the record gets when the pipeline sets it")


class ExternalConnectionModel(BaseModel):
    """What the customer's own pipeline connects with. Never a secret."""

    role: Literal["origin", "transform"] = Field(
        description="origin writes the landing topic; transform reads it and writes the transformed one"
    )
    reads: str | None = Field(
        default=None, description="The topic a transform consumes; null for an origin"
    )
    writes: str = Field(description="The topic the pipeline produces to")
    consumer_group: str | None = Field(
        default=None,
        description="The consumer group a transform must read in; null for an origin",
    )
    bootstrap: str = Field(description="The broker address the pipeline connects to")
    security_protocol: str = Field(description="The broker's security protocol for this deployment")
    sasl_mechanism: str = Field(
        description="The SASL mechanism the broker contract derives, empty where there is no auth"
    )
    credential_ref: str | None = Field(
        default=None,
        description="Where the pipeline's own Kafka credential is kept, as the operator set it",
    )
    org: str | None = Field(
        default=None,
        description=(
            "The registered org the records belong to. Null is your org, or the unassigned "
            "tenant while none is named"
        ),
    )
    allowed_org_ids: list[str] = Field(
        description="Further tenant ids a record may keep in _org_id; any other is replaced"
    )
    allowed_sources: list[str] = Field(
        description="Further source names a record may keep in _source; any other is replaced"
    )
    header_fields: list[HeaderFieldModel] = Field(
        description="The common header fields the loader reads, in column order"
    )
    sample_record: dict[str, Any] = Field(
        description="A record carrying every header field, for the pipeline to copy"
    )


class SourceDetailResponse(Source):
    """Full source definition with per-version build/plan/deploy status."""

    versions: dict[str, SourceVersionDetail] = Field(  # ty: ignore[incompatible-attribute-override]  # the response model narrows the field, never writes it
        default_factory=dict,
        description="Version id -> configuration snapshot and pipeline artifacts",
    )
    connection: ExternalConnectionModel | None = Field(
        default=None,
        description=(
            "Where the customer's own pipeline plugs in, for a source with an external "
            "origin or transform; null otherwise"
        ),
    )


class ExternalLagResponse(BaseModel):
    """How far the customer's transform is behind on the landing topic."""

    source: str
    consumer_group: str
    topic: str
    lag: int | None = Field(
        description="Records the group has not committed past; null when the broker was not reached"
    )
    committed: bool | None = Field(
        description="False while the group has never committed, so every record counts as unread"
    )
    state: str | None = Field(
        description="The group's state (stable, empty, dead, ...); null when not reached"
    )
    members: int | None = Field(description="Live consumers in the group; null when not reached")
    error: str | None = Field(
        default=None, description="Why the broker could not be asked; null on an answer"
    )


class FlowTransformModel(BaseModel):
    """The transform stage, when the source has one."""

    engine: str = Field(description="The engine the source names; external for the customer's own")
    app: str | None = Field(
        default=None,
        description="Catalogued app running it, e.g. dfe-transform-vrl; null for external",
    )
    instance: str | None = Field(
        default=None,
        description="Its deployed name, e.g. dfe-transform-vrl-auth; null for external",
    )
    variant: str | None = Field(
        default=None,
        description="The compiled-in program it runs, where the app offers a catalogue of them",
    )
    endpoint: str | None = Field(
        default=None, description="Direct: the address records reach it on. Null on the bus."
    )
    topics: list[str] | None = Field(
        default=None, description="Bus: the landing and transformed topics. Null on direct."
    )
    consumer_group: str | None = Field(
        default=None,
        description="Bus: the consumer group it reads the landing topic in. Null on direct.",
    )


class FlowOutputsModel(BaseModel):
    """Where the records end up."""

    loader: str = Field(
        description="The topic the loader consumes, or the endpoint it is pushed to"
    )
    archive: bool = Field(
        description="Whether the archiver also keeps the raw record off the landing topic"
    )


class SourceFlowResponse(BaseModel):
    """One source's whole path, as the resolver reports it.

    The wire shape of ``dfe_engine.source.flow.SourceFlow``, and the only copy of
    it: everything here is built by ``_flow_response`` from that dataclass, so a
    stage the resolver gains is a field added in one place.
    """

    source: str
    transport: str = Field(
        description="bus: a broker holds records between stages; direct: no store"
    )
    carrier: str = Field(
        description="What carries it here - the bus provider, or the direct protocol"
    )
    origin: str | None = Field(
        default=None,
        description="receiver, fetcher, external, or null when nothing selects the records",
    )
    input: str = Field(
        description=(
            "The receiver match that selects the records, the fetcher instance polling them, "
            "or the landing topic an external pipeline writes"
        )
    )
    transform: FlowTransformModel | None = None
    outputs: FlowOutputsModel
    table: str


def _flow_response(flow: SourceFlow) -> SourceFlowResponse:
    """The resolver's answer on the wire."""
    return SourceFlowResponse(
        source=flow.source,
        transport=flow.transport,
        carrier=flow.carrier,
        origin=flow.origin,
        input=flow.input,
        transform=(
            FlowTransformModel(
                engine=flow.transform.engine,
                app=flow.transform.app,
                instance=flow.transform.instance,
                variant=flow.transform.variant,
                endpoint=flow.transform.endpoint,
                topics=list(flow.transform.topics) if flow.transform.topics else None,
                consumer_group=flow.transform.group,
            )
            if flow.transform
            else None
        ),
        outputs=FlowOutputsModel(loader=flow.outputs.loader, archive=flow.outputs.archive),
        table=flow.table,
    )


class SourceSignalsResponse(BaseModel):
    """What this source's records are actually doing, beside its definition.

    A reading is null when the window holds nothing to compute it from, and the
    console hides a null rather than showing a zero: an absent series means "not
    measurable here", which is a different statement from "no records".
    """

    source: str
    table: str = Field(description="The ClickHouse table these records land in.")
    landed_in_default: bool = Field(
        description=(
            "True when that table is the platform's default landing table, which "
            "every unmatched record shares. The loader counts records per TABLE, "
            "so the rate below then covers the whole table rather than this source "
            "alone."
        )
    )
    window_seconds: int = Field(description="How far back the readings look.")
    records_per_min: float | None = Field(
        description="Records a minute across the window; null when no series answers."
    )
    last_seen: str | None = Field(
        description=(
            "UTC ISO-8601 timestamp of the last increase in the window; null when "
            "the counter never moved. A flat counter keeps reporting after traffic "
            "stops, so a present series is not itself an arrival."
        )
    )


class SourceVersionGetDetailResponse(SourceVersionGetResponse):
    """Single-version GET with build/plan/deploy status on ``version``."""

    version: SourceVersionDetail = Field(  # ty: ignore[incompatible-mutable-override]  # the response model narrows the field, never writes it
        ...,
        description="Configuration snapshot for ``selected`` plus pipeline artifacts",
    )
    connection: ExternalConnectionModel | None = Field(
        default=None,
        description=(
            "Where the customer's own pipeline plugs in, for a ``selected`` version with an "
            "external origin or transform; null otherwise"
        ),
    )


# -- Endpoints --


_SEARCH_FIELDS = ("source", "display_name", "description")


SourcesList = Annotated[
    ListQuery,
    Depends(
        list_query(
            order_by=(
                "source",
                "display_name",
                "enabled",
                "current",
                "deployed_version",
                "updated_at",
            ),
            tiebreak="source",
            search=_SEARCH_FIELDS,
        )
    ),
]


@router.get(
    "",
    openapi_extra=scalo_extra(mcp=McpHints()),
    response_model=SourceSummaryPage,
    dependencies=[Depends(require_own_org_action(scopes_dict["source_read"]))],
)
def list_sources(
    request: Request,
    user: CurrentUser,
    registry: SourceReg,
    query: SourcesList,
    view: GetView,
    enabled: bool | None = Query(None, description="Filter by enabled status"),
):
    """List the sources: the kinds of data held, and how each one is stored.

    A source may share the landing table with others. The landing source (``main``),
    where events arrive first, is listed first unless a filter leaves it out. A
    caller held to its orgs doesn't see a source bound to another org. The full form
    adds ``objects``, a folder tree of every match on top of the page. The basic form
    leaves it empty, which is enough to find a source.
    """
    raw_sources = readable_by_caller(
        request, user, registry.list_sources(enabled_only=bool(enabled))
    )

    if enabled is False:
        raw_sources = [s for s in raw_sources if not s.get("enabled", True)]

    raw_sources = filter_by_search(raw_sources, query)
    raw_sources = sort_by_order(raw_sources, query.order_by)
    raw_sources = _pin_landing_source_first(raw_sources)

    summaries = [_to_summary(row) for row in raw_sources]
    page = SourceSummaryPage.from_summaries(summaries, query, bound={"enabled": enabled})
    if view is View.BASIC:
        page.objects = SourceSummaryTree()
    return page


def held_source_orgs(request: Request, user: AuthContext) -> set[str] | None:
    """The org names ``user`` may read fetcher sources of, or None when it may read every org.

    See :func:`~dfe_engine.api.deps.held_org_names`.
    """
    return held_org_names(request, user, scopes_dict["source_read"])


def source_model_is_readable(source: Source, held: set[str] | None) -> bool:
    """:func:`source_is_readable` for a stored source."""
    return source_is_readable(source.fetcher_orgs(), held, source.external_orgs())


def readable_by_caller(
    request: Request, user: AuthContext, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The source rows ``user`` may list: all of them, or those of the orgs it is held to.

    Args:
        request: The request, for the settings, role definitions and org registry.
        user: The caller's auth context.
        rows: The registry's list rows.

    Returns:
        The rows the caller may list, in their order.
    """
    held = held_source_orgs(request, user)
    return [
        row
        for row in rows
        if source_is_readable(row.get("fetcher_orgs") or (), held, row.get("external_orgs") or ())
    ]


def require_source_readable(
    request: Request,
    user: AuthContext,
    registry: SourceReg,
    name: str,
    *,
    action: str | None = None,
) -> None:
    """Refuse a read of the source ``name`` when it is bound to an org the caller lacks.

    The rule :func:`readable_by_caller` lists by, over the orgs the caller holds
    ``action`` in, ``source:read`` where none is given. A name no source holds passes, so
    the handler answers it with its own 404. A stored source that can't be read is
    refused, because its org is unknown and the error quotes stored values.

    Raises:
        ProblemError: 403 ``org_not_granted`` for a source bound to an org the caller
            is not known to hold.
    """
    if action is None:
        held = held_source_orgs(request, user)
    else:
        held = held_org_names(request, user, action)
    if held is None:
        return
    try:
        readable = source_model_is_readable(registry.get_source(name), held)
    except SourceNotFoundError:
        return
    except SourceUnreadableError:
        readable = False
    if not readable:
        raise ProblemError(
            403,
            f"Source {name!r} is not bound to an org the caller holds",
            code="org_not_granted",
        )


def require_source_in_held_orgs(
    name: str, request: Request, user: CurrentUser, registry: SourceReg
) -> None:
    """Dependency form of :func:`require_source_readable` for a route with a ``{name}`` path."""
    require_source_readable(request, user, registry, name)


_CREATED_APPS_NOT_SYNCED = {
    "model": SourceResponse,
    "description": (
        "The source was stored and the apps were not brought into step with it: "
        "apps_sync_error says why, and POST /sources/reconcile-apps retries it. Or, "
        "with review_required, the source awaits review on a branch and main does "
        "not carry it yet"
    ),
}


@router.post(
    "",
    response_model=SourceResponse,
    status_code=201,
    responses={
        202: _CREATED_APPS_NOT_SYNCED,
        409: {
            "description": (
                "Source name already exists (code conflict), the name is the core "
                "landing the engine owns and reconciles itself (code conflict), "
                "receiver match duplicates another enabled source (code match_conflict), "
                "or an alias is another source's under the same profile (code alias_conflict)"
            ),
        },
        **_INVALID_RULE,
    },
    dependencies=[Depends(require_action(scopes_dict["source_write"]))],
)
def create_source(
    body: SourceWriteRequest,
    user: CurrentUser,
    registry: SourceReg,
    request: Request,
    response: Response,
):
    """Create a new source from a flat source definition (initial version ``1.0.0``).

    ``header`` is optional: when omitted, no common-header profile is stored on the
    version (DDL compose uses meta/derived columns only until a header is set).

    A schema pin naming nothing is accepted here so a source can be written before
    its schema, while ``/sources/import`` refuses one because an exported bundle
    brings every schema it pins.

    201 when the apps follow the new source, 202 when the source is stored and the
    reconcile that brings the apps into step with it did not complete, or when
    production+team sent it to review (``review_required``).
    """
    name = body.source

    if not name:
        raise ProblemError(422, "'source' field is required", code="validation_error")

    if registry.source_exists(name):
        raise ProblemError(409, f"Source {name!r} already exists", code="conflict")
    _refuse_unknown_fetched_org(request, body)

    routing = ReviewRouting()
    try:
        source = registry.create_source_from_write(body, created_by=user.user_id, routing=routing)
    except SourceValidationError as e:
        _raise_save_validation_http(e)
    audit_resource_change(
        user.user_id, "source", source.source, "created", routing_audit_detail(routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    if routing.review_required:
        response.status_code = 202
        return _source_response(source, message="created", routing=routing)
    apps = reconcile_derived_apps(request, user, registry)
    if apps.error is not None:
        response.status_code = 202
    return _source_response(source, message="created", apps=apps)


@router.get(
    "/catalogue",
    response_model=Page[CatalogueEntryObject],
    dependencies=[Depends(require_own_org_action(scopes_dict["source_read"]))],
)
def list_catalogue(
    user: CurrentUser,
    registry: SourceReg,
    settings: Settings,
    query: ListParams,
    intake: str | None = Query(
        None,
        description="Only entries that arrive this way "
        f"({', '.join(source_catalogue_module.DEFAULT_ORIGIN_ORDER)})",
    ),
    search: str | None = Query(None, description="Search the entry name, package and data stream"),
    tags: list[str] | None = Query(
        None,
        description=(
            "Only entries in one of these holding directories. Repeat the param for more "
            "than one. untagged is the files that sit in the catalogue root. Omit it to "
            "list the whole catalogue"
        ),
    ),
    engine: str | None = Query(
        None,
        description=(
            "Only entries whose transform engine is this one, matched without regard to "
            "case. An engine no entry uses lists nothing. Omit it to list every engine"
        ),
    ),
    include_stored: bool = Query(
        False,
        description=(
            "List entries already stored as a source too. Off by default, so the "
            "create-from-catalogue page offers only what is left to create"
        ),
    ),
) -> Page[CatalogueEntryObject]:
    """List the sources the installed dfe-schemas catalogue ships ready to create.

    ``tags`` keeps an entry whose holding directory is one of the names given.
    ``untagged`` is a file that sits in the catalogue root, and omitting ``tags``
    lists every entry. ``engine`` keeps an entry whose transform engine is that
    one, without regard to case, and an engine no entry uses lists nothing. An
    entry already stored as a source is left out unless ``include_stored`` is set,
    matched on the catalogue entry name even when the source was given a different
    one. A source written by hand does not hide an entry. Each entry says whether
    the deployed transform ships its default variant, read off that app's mounted
    contract, so a console can hold back an entry the create would refuse. It also
    says whether this deployment can run the entry at all: a source that needs a
    per-source app (a fetcher or a transform) is refused on a gRPC deployment.
    """
    catalogue = _source_catalogue()
    if intake is not None and intake not in source_catalogue_module.INTAKES:
        raise ProblemError(
            422,
            f"Unknown intake {intake!r}. Must be: "
            f"{', '.join(sorted(source_catalogue_module.INTAKES))}",
            code="validation_error",
        )

    taken = (
        set()
        if include_stored
        else {
            source.from_catalogue_item
            for source in registry.get_all_sources()
            if source.from_catalogue_item is not None
        }
    )
    entries = [
        entry
        for entry in catalogue.entries.values()
        if entry.name not in taken and (intake is None or intake in entry.intakes)
    ]
    if engine:
        wanted_engine = engine.casefold()
        entries = [
            entry
            for entry in entries
            if entry.request.transform is not None
            and entry.request.transform.engine.casefold() == wanted_engine
        ]
    wanted = {tag.casefold() for tag in tags or [] if tag}
    if wanted:
        entries = [entry for entry in entries if entry.tag.casefold() in wanted]
    if search:
        needle = search.lower()
        entries = [
            entry
            for entry in entries
            if needle in entry.name.lower()
            or needle in entry.package.lower()
            or needle in entry.data_stream.lower()
        ]
    # Entries are held in name order, and only the page served is judged against the contract.
    bound = {"intake": intake, "search": search, "tags": tags, "engine": engine}
    page = paginate(
        [entry.name for entry in entries], query, bound={**bound, "include_stored": include_stored}
    )
    rows = [
        _to_catalogue_object(entry=catalogue.entries[name], settings=settings)
        for name in page.items
    ]
    return Page[CatalogueEntryObject](
        items=rows, next_page_token=page.next_page_token, total_size=page.total_size
    )


@router.get(
    "/catalogue-tags",
    response_model=Page[CatalogueTagObject],
    dependencies=[Depends(require_own_org_action(scopes_dict["source_read"]))],
)
def list_catalogue_tags(
    user: CurrentUser,
    query: ListParams,
    name: str | None = Query(
        None,
        description=(
            "Keep tags whose directory key or display name starts with this. The match ignores case"
        ),
    ),
) -> Page[CatalogueTagObject]:
    """List the directories under the catalogue that hold source files.

    A tag is one directory directly under ``catalogue/``. Files that sit in the
    catalogue root, rather than in one of those directories, are the tag
    ``untagged``. ``id`` is the directory key. ``name`` and ``description`` come
    from ``registries/catalogue-tags.yaml`` beside that catalogue. ``name`` keeps
    a tag whose key or display name starts with it, so ``act`` matches
    ``active-mq`` and does not match a name that only contains those letters later.
    """
    try:
        directory = source_catalogue_module.catalogue_tags_directory()
    except source_catalogue_module.SourceCatalogueError as exc:
        logger.error("Source catalogue unreadable", error=str(exc))
        raise ProblemError(
            502,
            "the source catalogue could not be read; the engine log has the reason",
            code="catalogue_error",
        ) from exc
    tags = source_catalogue_module.catalogue_tag_list(directory=directory, name=name)
    return paginate(
        [CatalogueTagObject(description=tag.description, id=tag.id, name=tag.name) for tag in tags],
        query,
        bound={"name": name},
    )


@router.get(
    "/engines",
    response_model=Page[TableEngineObject],
    dependencies=[Depends(require_own_org_action(scopes_dict["source_read"]))],
)
def list_table_engines(
    user: CurrentUser,
    query: ListParams,
) -> Page[TableEngineObject]:
    """List the table engines a source may select, from dfe-schemas ``registries/engines.yaml``."""
    rows = [
        TableEngineObject(
            argument_hint=option.argument_hint,
            arguments=option.arguments,
            description=option.description,
            name=option.name,
        )
        for option in engine_registry().options
    ]
    return paginate(rows, query)


@router.get(
    "/reserved-names",
    response_model=Page[str],
    dependencies=[Depends(require_own_org_action(scopes_dict["source_read"]))],
)
def list_reserved_names(user: CurrentUser, settings: Settings, query: ListParams) -> Page[str]:
    """List the names a source may not take, because the core schema owns a table of that name.

    The tables are those the core manifest declares in this deployment's data
    database, the landing table (``main``) among them, in name order. A write of a
    source named for one is refused with a 409 ``conflict``, so a console can
    refuse the name before it saves. A source name is a lowercase DNS label, which
    has no ``_``, so a name here that has one can never be a source's.
    """
    reserved = data_table_names(data_database=settings.clickhouse.effective_data_database)
    return paginate(sorted(reserved), query)


_CATALOGUE_CONFLICTS = frozenset(
    {"alias_conflict", "conflict", "match_conflict", "missing_variant"}
)


def _catalogue_failure(
    entry: str, exc: Exception, *, source: str = "", code: str = ""
) -> CatalogueSourceFailure:
    """One entry's refusal, using the same codes the single-source create answers with."""
    if not code:
        if isinstance(exc, source_catalogue_module.SourceCatalogueError):
            code = "catalogue_error"
        elif isinstance(exc, SourceValidationError):
            code = _failure_code(exc)
        else:
            code = "validation_error"
    if isinstance(exc, (*_CONFLICTS, SourceMatchConflictError)):
        source = source or exc.source
    return CatalogueSourceFailure(entry=entry, source=source, code=code, message=str(exc))


def _catalogue_http_failure(
    entry: str, exc: ProblemError, *, source: str
) -> CatalogueSourceFailure:
    """A refusal raised as HTTP, recorded on the entry instead of aborting the batch."""
    return CatalogueSourceFailure(
        entry=entry, source=source, code=exc.problem.code or "validation_error", message=str(exc)
    )


def _catalogue_source_name(write: SourceWriteRequest) -> str:
    """The name a compiled catalogue write carries.

    ``SourceWriteRequest.source`` is optional because an update may omit it. A
    catalogue compile always sets it.
    """
    if write.source is None:
        raise ValueError("catalogue write has no source name")
    return write.source


def _compile_catalogue_item(
    catalogue: source_catalogue_module.SourceCatalogue,
    item: CatalogueSourceItem,
    *,
    request: Request,
) -> SourceWriteRequest | CatalogueSourceFailure:
    """The write body for one entry, or the refusal that stops that entry only."""
    try:
        write = source_catalogue_module.write_request_for(
            archive=item.archive,
            entry=catalogue.entry(name=item.entry),
            intake=item.intake,
            name=item.name,
            transport=item.transport,
            variant=item.variant,
        )
    except source_catalogue_module.SourceCatalogueError as exc:
        return _catalogue_failure(item.entry, exc)
    except ValueError as exc:
        return _catalogue_failure(item.entry, exc)
    name = _catalogue_source_name(write)
    try:
        _refuse_unknown_fetched_org(request, write)
    except ProblemError as exc:
        return _catalogue_http_failure(item.entry, exc, source=name)
    available = source_catalogue_module.variant_availability(transform=write.transform)
    if available.state == "missing_variant" and write.transform is not None:
        return CatalogueSourceFailure(
            entry=item.entry,
            source=name,
            code="missing_variant",
            message=available.reason,
        )
    return write


def _catalogue_status(
    created: list[CatalogueCreatedSource],
    failed: list[CatalogueSourceFailure],
    *,
    apps_error: str | None,
) -> int:
    """201 when every entry was stored, 202 when the apps did not follow.

    A request that was accepted answers 200 when any entry was refused, including
    when every entry was refused for a reason other than a conflict. Nothing stored
    is 409 when every refusal is a conflict or a missing variant. A failure before
    any source can be written is not decided here: it is the ordinary ``{code, message}`` error.
    """
    if created:
        if apps_error:
            return 202
        if failed:
            return 200
        return 201
    if failed and all(item.code in _CATALOGUE_CONFLICTS for item in failed):
        return 409
    return 200


@router.post(
    "/from-catalogue",
    response_model=CatalogueSourcesResponse,
    status_code=201,
    responses={
        200: {
            "model": CatalogueSourcesResponse,
            "description": (
                "The request was accepted. created is what was stored and failed "
                "names each entry that was not, including when every entry was refused"
            ),
        },
        202: {
            "model": CatalogueSourcesResponse,
            "description": (
                "The entries in created were stored, and the apps were not brought "
                "into step with them: apps_sync_error says why, and POST "
                "/sources/reconcile-apps retries it"
            ),
        },
        409: {
            "model": CatalogueSourcesResponse,
            "description": (
                "Nothing was stored. Every entry was refused because it conflicts with "
                "a source that already exists, with the core landing, with another "
                "source's match, or with another source's alias under the same profile, "
                "or because the deployed transform does not ship its variant (code "
                "missing_variant)"
            ),
        },
        422: {
            "description": (
                "The request failed before any source could be written. The body is "
                "{code, message}: the selection is longer than 50, empty, or not a valid request"
            ),
        },
    },
    dependencies=[Depends(require_action(scopes_dict["source_write"]))],
)
def create_sources_from_catalogue(
    body: CatalogueSourcesRequest,
    user: CurrentUser,
    registry: SourceReg,
    request: Request,
    response: Response,
) -> CatalogueSourcesResponse:
    """Create a source for each catalogue entry, on the intake named or on every one it lists.

    The match rule comes from the intake. With none named it takes the records of
    every intake the entry lists, or the entry's fetcher alone where it has one. A
    variant the deployed transform's contract does not list is refused for that
    entry, and one whose contract is not mounted is allowed. The source records the
    catalogue entry and its intake where it has just one, and a later edit leaves
    both in place.

    At most 50 entries. A longer or empty selection is refused before anything is
    stored, as ``{code, message}``. Entries are stored in the order given. One
    entry's refusal is recorded in ``failed`` and the rest continue. The response
    is 200 when any entry was refused for a reason other than a conflict, including
    when nothing was stored. Nothing stored is 409 when every refusal is a conflict
    or a missing variant. The apps are reconciled once, after the entries that
    could be stored.
    """
    catalogue = _source_catalogue()
    created: list[CatalogueCreatedSource] = []
    failed: list[CatalogueSourceFailure] = []
    held: list[str] = []
    review = ReviewRouting()
    for item in body.entries:
        compiled = _compile_catalogue_item(catalogue, item, request=request)
        if isinstance(compiled, CatalogueSourceFailure):
            failed.append(compiled)
            continue
        write = compiled
        name = _catalogue_source_name(write)
        if registry.source_exists(name):
            failed.append(
                CatalogueSourceFailure(
                    entry=item.entry,
                    source=name,
                    code="conflict",
                    message=f"Source {name!r} already exists",
                )
            )
            continue
        one = ReviewRouting()
        try:
            source = registry.create_source_from_write(write, created_by=user.user_id, routing=one)
        except SourceValidationError as exc:
            failed.append(_catalogue_failure(item.entry, exc, source=name))
            continue
        audit_resource_change(
            user.user_id, "source", source.source, "created", routing_audit_detail(one)
        )
        if one.review_required:
            review.fold(one)
            held.append(source.source)
            continue
        created.append(
            CatalogueCreatedSource(
                entry=item.entry,
                source=source.source,
                current=source.current,
                deployed_version=source.deployed_version,
                versions=sorted(source.versions.keys()),
            )
        )
    apps = AppsSync(changes=[])
    if created:
        apps = reconcile_derived_apps(request, user, registry)
    response.status_code = _catalogue_status(created, failed, apps_error=apps.error)
    set_review_headers(response, review_required=review.review_required, pr_url=review.first_pr_url)
    return CatalogueSourcesResponse(
        **review_fields(review),
        created=created,
        failed=failed,
        awaiting_review=held,
        apps_synced=apps.changes,
        apps_sync_error=apps.error,
        restart_required=apps.restart_required,
    )


@router.get(
    "/{name}/versions/{version}",
    response_model=SourceVersionGetDetailResponse,
    dependencies=[
        Depends(require_own_org_action(scopes_dict["source_read"])),
        Depends(require_source_in_held_orgs),
    ],
)
def get_source_version(
    name: str,
    version: str,
    user: CurrentUser,
    registry: SourceReg,
    settings: Settings,
):
    """Get one immutable source version snapshot by id, with build/deploy status."""
    try:
        source = registry.get_source(name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source '{name}' not found", code="not_found") from None

    if version not in source.versions:
        raise ProblemError(
            404, f"Version '{version}' not found for source '{name}'", code="not_found"
        )

    store = SourceDeploymentStore.from_settings(settings)
    try:
        deploy_doc = store.load_deploy_document(source.source)
    except STORED_YAML_ERRORS as exc:
        logger.warning("source record not readable", source=name, error=load_fault(exc))
        deploy_doc = None
    version_ids = sorted(source.versions.keys())
    prev_deployed = previous_deployed_version_ids(source, deploy_doc)
    snap = source.versions[version]
    return SourceVersionGetDetailResponse(
        source=source.source,
        resource_type=source.resource_type,
        display_name=source.display_name,
        description=source.description,
        state=source.state,
        enabled=source.enabled,
        current=source.current,
        deployed_version=source.deployed_version,
        selected=version,
        versions=version_ids,
        previous_deployed_versions=prev_deployed,
        current_table_topic_type=source.table_topic_type,
        version=_version_detail_from_snapshot(source.source, version, snap, store),
        connection=_connection_model(source, settings, version),
    )


@router.get(
    "/{name}/columns",
    openapi_extra=scalo_extra(mcp=McpHints()),
    response_model=Page[SchemaColumn],
    dependencies=[
        Depends(require_own_org_action(scopes_dict["source_read"])),
        Depends(require_source_in_held_orgs),
    ],
)
def get_source_schema_columns(
    name: str,
    user: CurrentUser,
    registry: SourceReg,
    request: Request,
    settings: Settings,
    query: ListParams,
    version: str | None = Query(
        None,
        description="Source version id (defaults to deployed_version)",
    ),
) -> Page[SchemaColumn]:
    """List the columns of a source's table, each with its type, use case and description."""
    from dfe_engine.schema.schema_builder_v2 import (
        SchemaBuildError,
        SchemaBuilderV2,
        inherited_builder_kwargs,
    )
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.source.type_registry import TypeRegistry, TypeRegistryError

    try:
        source = registry.get_source(name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source '{name}' not found", code="not_found") from None

    version_id = version or source.runtime_version_id()
    if version_id not in source.versions:
        raise ProblemError(
            404, f"Version '{version_id}' not found for source '{name}'", code="not_found"
        )

    snap = source.versions[version_id]
    if not SchemaBuilderV2.version_snapshot_has_schema_files(snap):
        raise no_schema_error(name, version_id)

    settings = ttl_settings(request, settings)
    builder = SchemaBuilderV2(
        TypeRegistry.default(),
        schemas_base_dir=settings.schemas.schemas_dir or None,
        derived_base_dir=derived_reference_root(settings),
        **inherited_builder_kwargs(settings),
    )
    try:
        columns = builder.load_columns_for_source_version(source, source_version=version_id)
    # Both, and neither is redundant: the builder re-raises a profile or meta_schema
    # SchemaLoadError as SchemaBuildError, so which one arrives depends on where
    # the load failed. TypeRegistryError is a profile type the registry does not know.
    # Narrowing to fewer answers 500 for the rest.
    except (SchemaBuildError, SchemaLoadError, TypeRegistryError) as exc:
        raise ProblemError(400, str(exc), code="schema_error") from exc

    all_columns = [_to_api_schema_column(col) for col in columns]
    return paginate(all_columns, query, bound={"version": version})


@router.post(
    "/{name}/build",
    response_model=SchemaBuildResult,
    dependencies=[Depends(require_action(scopes_dict["source_deploy"]))],
)
def build_source_schema(
    name: str,
    user: CurrentUser,
    registry: SourceReg,
    request: Request,
    settings: Settings,
    version: str | None = Query(
        None,
        description="Source version id (defaults to deployed_version)",
    ),
) -> SchemaBuildResult:
    """Build complete schema (DDL) from a source version snapshot.

    Runs the v2 YAML -> DDL pipeline and returns the generated DDL
    without executing it against ClickHouse.
    """
    from dfe_engine.schema.schema_builder_v2 import SchemaBuildError, SchemaBuilderV2
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.source.type_registry import TypeRegistryError

    try:
        source = registry.get_source(name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source '{name}' not found", code="not_found") from None

    version_id = version or source.runtime_version_id()
    if version_id not in source.versions:
        raise ProblemError(
            404, f"Version '{version_id}' not found for source '{name}'", code="not_found"
        )

    snap = source.versions[version_id]
    if not SchemaBuilderV2.version_snapshot_has_schema_files(snap):
        raise no_schema_error(name, version_id)

    settings = ttl_settings(request, settings)
    store = SourceDeploymentStore.from_settings(settings)
    try:
        result, _build_artifact = ensure_build_artifact(
            store,
            source,
            version_id=version_id,
            schemas_base_dir=settings.schemas.schemas_dir or None,
            refresh=True,
            settings=settings,
            field_map_registry=get_field_map_registry_optional(),
        )
    except (SchemaBuildError, SchemaLoadError, TypeRegistryError) as exc:
        raise ProblemError(400, str(exc), code="build_error") from exc

    columns = [_to_api_schema_column(col) for col in result.columns]

    ddl = None
    if result.create_table_ddl:
        ddl = DDLResult(
            source_name=name,
            create_table=result.create_table_ddl,
            views={k: v for k, v in (result.view_ddls or {}).items()},
        )

    audit_resource_change(user.user_id, "schema", name, "executed")
    return SchemaBuildResult(
        source_name=name,
        version=version_id,
        columns=columns,
        ddl=ddl,
        validation_errors=list(result.validation_errors),
    )


@router.post(
    "/{name}/plan",
    response_model=SourcePlanResponse,
    dependencies=[
        Depends(require_action(scopes_dict["source_deploy"])),
        Depends(read_under_budget),
    ],
)
def plan_source_deploy(
    name: str,
    user: CurrentUser,
    registry: SourceReg,
    ch_client: ClickHouseClient,
    request: Request,
    settings: Settings,
    version: str | None = Query(
        None,
        description="Source version id (defaults to current working version)",
    ),
) -> SourcePlanResponse:
    """Dry-run ClickHouse deploy: DDL statements and validation errors (not persisted)."""
    from dfe_engine.schema.plan import platform_probe
    from dfe_engine.schema.schema_builder_v2 import (
        SchemaBuildError,
        SchemaBuilderV2,
        inherited_builder_kwargs,
    )
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.source.type_registry import TypeRegistry, TypeRegistryError

    source, version_id = _resolve_source_version(registry, name, version, default_current=True)
    snap = source.versions[version_id]
    if not SchemaBuilderV2.version_snapshot_has_schema_files(snap):
        raise no_schema_error(name, version_id)

    settings = ttl_settings(request, settings)
    # The plan shows the DDL the deploy would apply, so it probes the same server.
    platform = platform_probe(settings, ch_client).platform
    try:
        result = run_source_build(
            source,
            version_id=version_id,
            schemas_base_dir=settings.schemas.schemas_dir or None,
            platform=platform,
            settings=settings,
            field_map_registry=get_field_map_registry_optional(),
        )
    except (SchemaBuildError, SchemaLoadError, TypeRegistryError) as exc:
        raise ProblemError(400, str(exc), code="build_error") from exc

    builder = SchemaBuilderV2(
        TypeRegistry.default(),
        schemas_base_dir=settings.schemas.schemas_dir or None,
        derived_base_dir=derived_reference_root(settings),
        platform=platform,
        **inherited_builder_kwargs(settings),
    )
    db = settings.clickhouse.effective_data_database
    try:
        planned = plan_deploy_statements(
            builder,
            source,
            version_id,
            result,
            db=db,
            ch_client=ch_client,
        )
    except SchemaApplyError as exc:
        raise _ch_unreadable(exc, name) from exc
    plan = plan_from_build(
        result,
        version=version_id,
        statements=planned.statements,
        table_exists=planned.table_exists,
        ttl_change=planned.ttl_change,
    )
    audit_resource_change(user.user_id, "source", name, "planned")
    return _plan_to_response(plan)


class _TopicsNotCreatedError(Exception):
    """A source riding the bus could not get its topics from the broker, so it must not deploy.

    Attributes:
        failed: Each topic not created, with the reason ``ensure_topics`` recorded.
        ensured: The topics that were created or already existed.
    """

    def __init__(self, *, failed: list[tuple[str, str]], ensured: list[str]) -> None:
        """Record what the broker refused and what it took."""
        super().__init__(", ".join(name for name, _ in failed))
        self.failed = failed
        self.ensured = ensured


class _SourceTopics(NamedTuple):
    """What a deploy did to its source's Kafka topics."""

    ensured: list[str]
    failed: list[str]
    removed: list[str]
    pending: list[str]


def _rides_bus(source: Any, settings: Any, version_id: str | None) -> bool:
    """Whether *source* at this version, else its deployed one, moves its records over the bus."""
    declared = source.version(version_id).transport if version_id else source.transport
    return settings.transport.bus_present and (declared or settings.transport.default) == "bus"


def transform_instances(gc: Any) -> set[str] | None:
    """The instance names of every transform app in the deploy repo, or None without one.

    A transform instance is named for the source whose ``_load`` topic it writes.
    """
    if gc is None:
        return None
    return {app.instance for app in instances.instances_routed_by(gc, TRANSFORM_COMPILER)}


def _owner(source: Any, registry: Any) -> Any:
    """The source whose ``_load`` topic *source* is judged on, or None where none is registered.

    That is the source *source* lands under, which is *source* itself unless it
    lands on another's topic.
    """
    label = source.landing_label()
    if label == source.source:
        return source
    if registry is None or not registry.source_exists(label):
        return None
    return registry.get_source(label)


def _load_topic_made(source: Any, registry: Any, settings: Any) -> bool:
    """Whether the engine ever created the ``_load`` topic *source* is judged on.

    It does for each version of the topic's owner with a transform. A deploy also
    records the topic it left waiting, for an owner rewritten without that version.
    """
    owner = _owner(source, registry)
    if owner is not None and any(version.transform for version in owner.versions.values()):
        return True
    try:
        doc = SourceDeploymentStore.from_settings(settings).load_deploy_document(source.source)
    except STORED_YAML_ERRORS:
        return True
    deploy = doc.versions.get(source.deployed_version) if doc is not None else None
    return deploy is not None and bool(deploy.topics_pending_removal)


def _writer_groups(source: Any, registry: Any) -> list[str]:
    """The consumer group of every transform that can have written *source*'s ``_load`` topic.

    One for each transform engine a version of the topic's owner names, or for every
    engine where a rewritten definition names none. Empty where any of them has no group
    the app manifest can name, which holds the topic.
    """
    owner = _owner(source, registry)
    if owner is None:
        return []
    engines = {version.transform.engine for version in owner.versions.values() if version.transform}
    engines = engines or {EXTERNAL_ENGINE, *app_catalogue.transform_engines()}
    groups: list[str] = []
    for engine in sorted(engines):
        if engine == EXTERNAL_ENGINE:
            groups.append(external_consumer_group(owner.source))
            continue
        try:
            app = app_catalogue.descriptor(app_catalogue.transform_service(engine))
        except app_catalogue.UnknownAppError:
            return []
        group = app_catalogue.transform_group(app, owner.source)
        if not group:
            return []
        groups.append(group)
    return groups


def _settle_stranded(
    source: Any,
    topics: list[str],
    *,
    transforms: set[str] | None,
    admin: Any,
    settings: Any,
    registry: Any,
) -> tuple[list[str], list[str]]:
    """Delete each stranded topic nothing writes and nothing has left to read, and keep the rest.

    ``transforms`` is the transform instances the deploy repo carries. None means
    there is no deploy repo, so whether a transform still writes the topic cannot
    be seen and every topic is kept. An instance gone from the deploy repo can
    still be running, so its transform's consumer group must also be idle.

    Returns:
        The topics removed and the ones pending removal.
    """
    from dfe_engine.kafka.topics import build_admin, clear_stranded_topics

    if transforms is None or source.landing_label() in transforms:
        logger.info(
            "stranded topic kept while a transform instance may still write it",
            source=source.source,
            topics=",".join(topics),
        )
        return [], list(topics)
    cleared = clear_stranded_topics(
        topics,
        admin=admin or build_admin(settings=settings),
        writers=_writer_groups(source, registry),
    )
    for topic in cleared.held:
        logger.info(
            "stranded topic kept", source=source.source, topic=topic.name, reason=topic.reason
        )
    if cleared.removed:
        logger.info(
            "stranded topic removed so the loader reads the source's landing topic",
            source=source.source,
            removed=",".join(cleared.removed),
        )
    return cleared.removed, [topic.name for topic in cleared.held]


def _run_now(work: Callable[[], None]) -> None:
    work()


def sweep_stranded_topics(
    registry: Any,
    settings: Any,
    transforms: set[str] | None,
    *,
    actor: str,
    in_turn: Callable[[Callable[[], None]], None] = _run_now,
) -> tuple[list[str], list[str]]:
    """Settle the stranded ``_load`` topic of every live source on the bus. Never raises.

    Only a source whose ``_load`` topic the engine ever created is looked up, so a
    deployment that never dropped a transform makes no broker call here. The
    first lookup the broker doesn't answer ends the pass.
    ``transforms`` is as :func:`_settle_stranded` takes it, ``actor`` is who
    each deletion is audited as, and ``in_turn`` runs the settling of one source
    where no source write can land during it.

    Returns:
        The topics removed and the ones still pending removal.
    """
    from dfe_engine.kafka.topics import (
        build_admin,
        stranded_source_topics,
        topics_managed,
        transformed_topic,
    )

    removed: list[str] = []
    pending: list[str] = []

    @contextlib.contextmanager
    def passing_over(source: Any) -> Generator[None]:
        """Leave *source* out where the one it lands on can't be read."""
        try:
            yield
        except SourceUnreadableError as exc:
            logger.warning("stranded topics not settled", source=source.source, error=str(exc))

    def settle(name: str, topics: list[str]) -> None:
        # Read again, since a write may have landed after the broker was asked.
        try:
            source = registry.get_source(name)
        except SourceNotFoundError, SourceUnreadableError:
            return
        if (
            source.state != "active"
            or not source.deployed_version
            or source.transform
            or not _rides_bus(source, settings, None)
            or topics != [transformed_topic(source.landing_label())]
            or _another_transform_writes(source, registry)
        ):
            return
        gone, kept = _settle_stranded(
            source,
            topics,
            transforms=transforms,
            admin=admin,
            settings=settings,
            registry=registry,
        )
        if gone:
            audit_resource_change(
                actor,
                "schema",
                source.source,
                "topics_removed",
                details={"topics_removed": gone},
            )
        removed.extend(gone)
        pending.extend(kept)

    try:
        if not topics_managed(settings):
            return removed, pending
        live = []
        for source in registry.get_all_sources(states=("active",)):
            if not source.deployed_version or not _rides_bus(source, settings, None):
                continue
            with passing_over(source):
                if _load_topic_made(source, registry, settings):
                    live.append(source)
        admin = build_admin(settings=settings) if live else None
        for source in live:
            found = stranded_source_topics(source, settings=settings, admin=admin)
            if found is None:
                break
            # Sources landing under one label share its topic, so it is settled once.
            topics = [topic for topic in found if topic not in removed + pending]
            if topics:
                with passing_over(source):
                    in_turn(functools.partial(settle, source.source, topics))
    except Exception as exc:  # the apps are reconciled whatever the broker answers
        logger.warning("stranded topics not settled", error=str(exc))
    return removed, pending


def _another_transform_writes(source: Any, registry: Any) -> bool:
    """Whether another source's running transform still writes the ``_load`` topic *source* is judged on.

    A source landing on another's topic is judged on that source's ``_load`` one. The
    engine runs a transform only for an active, deployed source, so only such an
    owner still writes it.
    """
    owner = source.landing_label()
    if registry is None or owner == source.source or not registry.source_exists(owner):
        return False
    other = registry.get_source(owner)
    if not (other.enabled and other.deployed_version):
        return False
    return bool(other.version(other.deployed_version).transform)


def _ensure_source_topics(
    source: Any,
    settings: Any,
    version_id: str | None = None,
    registry: Any = None,
    gc: Any = None,
) -> _SourceTopics:
    """Create the ``_land``/``_load`` topics this source needs, and settle a stranded one.

    Fatal where the source rides the bus: its receiver answers 503 for every
    record until the topic exists, so a deploy reporting success would be wrong.
    Off the bus (a brokerless or direct deployment) no stage reads the topics,
    and a failure is reported on the response instead.

    On the bus a ``_load`` topic left by a version that had a transform stops the
    loader reading the source's ``_land`` one. It is deleted here only where the
    deploy repo ``gc`` already carries no transform instance writing it, the
    transform's consumer group holds no live member, and no consumer group has
    records left to read on it. Otherwise it is reported as pending for a later
    apps reconcile to delete. The deploy goes ahead either way.

    Blocking librdkafka calls run in here, so callers on the event loop hand it to
    a thread. ``version_id`` is the version being deployed, not the deployed one.
    ``registry`` names the topic's owner and its transforms.

    Returns:
        The topics ensured, the ones not created, the stranded ones removed and
        the stranded ones pending removal.

    Raises:
        _TopicsNotCreatedError: The source rides the bus and a topic was not created.
    """
    from dfe_engine.kafka.topics import (
        build_admin,
        deployment_topic_specs,
        ensure_topics,
        source_replication_factor,
        stranded_source_topics,
        topics_managed,
        transformed_topic,
    )

    if not topics_managed(settings):
        return _SourceTopics([], [], [], [])

    # One admin for every pass. Each builds its own otherwise, and an unreachable
    # broker then costs another full librdkafka timeout on the request path.
    try:
        admin = build_admin(settings=settings)
    except Exception:
        admin = None

    specs = deployment_topic_specs(
        source,
        settings,
        replication_factor=source_replication_factor(settings, admin=admin),
        version_id=version_id,
    )
    outcome = ensure_topics(specs, admin=admin, settings=settings)
    ensured = outcome.created + outcome.existing
    rides_bus = _rides_bus(source, settings, version_id)
    if outcome.failed:
        logger.warning(
            f"Kafka topics not ensured for source '{source.source}': "
            f"{', '.join(f'{n} ({e})' for n, e in outcome.failed)}"
        )
        if rides_bus:
            raise _TopicsNotCreatedError(failed=outcome.failed, ensured=ensured)
    removed: list[str] = []
    pending: list[str] = []
    if rides_bus:
        stranded = stranded_source_topics(
            source, version_id=version_id, settings=settings, admin=admin
        )
        if stranded is None:
            # Recorded as pending, which is what makes a later apps reconcile ask again.
            pending = [transformed_topic(source.landing_label())]
        elif stranded and not _another_transform_writes(source, registry):
            removed, pending = _settle_stranded(
                source,
                stranded,
                transforms=transform_instances(gc),
                admin=admin,
                settings=settings,
                registry=registry,
            )
    return _SourceTopics(ensured, [name for name, _ in outcome.failed], removed, pending)


def _remove_source_topics(source: Any, settings: Any) -> tuple[list[str], list[str]]:
    """Delete the ``_land``/``_load`` topics this source's deploys created.

    The same dial that creates them removes them: an engine that manages a
    source's topics manages them for the source's whole life, and leaving them
    costs a partition assignment in the loader for a source nothing can write to.

    Non-fatal like the ensure, and blocking, so a caller on the event loop hands
    it to a thread. Returns the topics removed and the ones that could not be.
    """
    from dfe_engine.kafka.topics import source_topic_names

    return _remove_topics_named(source.source, source_topic_names(source), settings)


def _remove_topics_named(
    name: str, topics: list[str], settings: Any
) -> tuple[list[str], list[str]]:
    """Delete *topics* of source *name* where the engine manages topics. Blocking, never raises."""
    from dfe_engine.kafka.topics import remove_topics, topics_managed

    if not topics or not topics_managed(settings):
        return [], []

    outcome = remove_topics(topics, settings=settings)
    if outcome.failed:
        logger.warning(
            f"Kafka topics not removed for source '{name}': "
            f"{', '.join(f'{n} ({e})' for n, e in outcome.failed)}"
        )
    return outcome.removed, [topic for topic, _ in outcome.failed]


_SOURCE_DEPLOY_TASK_KIND = "source:deploy"


async def _execute_source_deploy(
    *,
    name: str,
    user: Any,
    registry: Any,
    settings: Any,
    request: Request,
    version: str | None,
    dry_run: bool,
    follows_review: MergedReview | None = None,
    recorded: bool = False,
) -> SchemaDeployResult:
    """Plan or deploy one source version. Shared by the single and bulk deploy paths.

    Where production+team sends the deployed-version record to review, the deploy is
    held: see :func:`_hold_source_deploy`. ``follows_review`` is the converge's, as
    :func:`reconcile_derived_apps` takes it. ``recorded`` says main already records the
    version, so a deploy that main has since moved past never writes it back.
    """
    ddl_settings = await run_blocking(functools.partial(ttl_settings, request, settings))
    if not dry_run and not recorded:
        held = await run_blocking(functools.partial(_held_version, registry, name, version))
        if held is not None:
            return await _hold_source_deploy(
                name=name,
                user=user,
                registry=registry,
                settings=ddl_settings,
                request=request,
                source=held[0],
                version_id=held[1],
            )
    applied = await run_blocking(
        functools.partial(_apply_source_schema, name, registry, ddl_settings, version, dry_run)
    )
    if isinstance(applied, SchemaDeployResult):
        return applied
    source, version_id, result, views, statements_applied, db, ttl_change = applied[:7]
    columns_added, views_skipped = applied.columns_added, applied.views_skipped
    await _rebuild_all_sources(
        registry=registry, settings=settings, sources=[name], state=request.app.state
    )

    store = SourceDeploymentStore.from_settings(settings)
    # Off the event loop: the admin calls block for their full timeout when no
    # broker answers, which is the norm on the Kafka-less profile.
    gc = getattr(request.app.state, "gitcrud", None)
    try:
        topics = await asyncio.to_thread(
            _ensure_source_topics, source, settings, version_id, registry, gc
        )
    except _TopicsNotCreatedError as exc:
        # The DDL and any topic created before the refusal changed state, so the attempt is audited.
        audit_resource_change(
            user.user_id,
            "schema",
            name,
            "deploy_failed",
            details={
                "version": version_id,
                "statements_applied": statements_applied,
                "topics_ensured": exc.ensured,
                "topics_failed": [topic for topic, _ in exc.failed],
            },
        )
        raise _topics_not_created(name, exc.failed) from exc

    deploy_result = SchemaDeployResult(
        source_name=name,
        version=version_id,
        dry_run=False,
        applied=True,
        create_table=result.create_table_ddl,
        views=views,
        views_skipped=list(views_skipped),
        validation_errors=[],
        statements_applied=statements_applied,
        topics_ensured=topics.ensured,
        topics_failed=topics.failed,
        topics_removed=topics.removed,
        topics_pending_removal=topics.pending,
        ttl_change=ttl_change,
        columns_added=list(columns_added),
    )
    record = ReviewRouting()
    apps = await run_blocking(
        functools.partial(
            _record_source_deploy,
            store,
            deploy_result,
            source,
            name,
            version_id,
            user,
            registry,
            request,
            record,
            follows_review=follows_review,
            recorded=recorded,
        )
    )

    # The HyperDX source is how an operator sees the rows the new table takes.
    # Without it the deploy lands and stays invisible until someone adds one.
    hyperdx_columns = [col.name for col in result.columns]
    hyperdx_teams, hyperdx_error = await _sync_hyperdx_source(request, source, db, hyperdx_columns)
    await _register_hyperdx_all_sources(database=db, request=request)

    deploy_result = deploy_result.model_copy(
        update={
            **review_fields(record),
            "apps_synced": apps.changes,
            "apps_sync_error": apps.error,
            "restart_required": apps.restart_required,
            "hyperdx_source_teams": hyperdx_teams,
            "hyperdx_source_error": hyperdx_error,
            "hyperdx_source_columns": hyperdx_columns,
        }
    )
    await run_blocking(functools.partial(store.save_deploy, deploy_result, source))
    # After the save: the registration reads the columns from the record just written.
    if hyperdx_error is not None:
        _reconcile_hyperdx_sources(request)

    # Topic creation mutates the broker, so it is attributable and belongs in the
    # audit record alongside the DDL rather than only in an unattributed log line.
    audit_resource_change(
        user.user_id,
        "schema",
        name,
        "deployed",
        details={
            "version": version_id,
            "topics_ensured": topics.ensured,
            "topics_failed": topics.failed,
            "topics_removed": topics.removed,
            "topics_pending_removal": topics.pending,
            "apps_synced": apps.changes,
        },
    )
    # Every stranded-topic deletion is audited under one action, whichever path made it.
    if topics.removed:
        audit_resource_change(
            user.user_id,
            "schema",
            name,
            "topics_removed",
            details={"topics_removed": topics.removed},
        )
    return deploy_result


def _held_version(registry: Any, name: str, version: str | None) -> tuple[Source, str] | None:
    """The source and version a deploy targets when its record would go to review, else None.

    A deploy of the version main already records changes no record, so nothing goes to
    review and it runs as anywhere else.
    """
    if not registry.holds_writes_for_review:
        return None
    source, version_id = _resolve_source_version(registry, name, version, default_current=True)
    if source.deployed_version == version_id:
        return None
    return source, version_id


async def _hold_source_deploy(
    *,
    name: str,
    user: Any,
    registry: Any,
    settings: Any,
    request: Request,
    source: Source,
    version_id: str,
) -> SchemaDeployResult:
    """Send a deploy's record to review and change nothing else until it merges.

    The schema is built and validated, and the record goes to its review branch. No
    DDL runs, no topic is created or removed, and the apps and HyperDX are left as
    main has them. The result is stored unapplied, so :func:`converge_merged_deploys`
    runs the deploy once main carries the version.
    """
    if registry.is_core(name):
        _raise_save_validation_http(SourceCoreResourceError(action="deploy", source=name))
    planned = await run_blocking(
        functools.partial(planned_source_schema, name, registry, settings, version_id)
    )
    held = planned.model_copy(update={"dry_run": False, "applied": False})
    store = SourceDeploymentStore.from_settings(settings)
    record = ReviewRouting()
    await run_blocking(
        functools.partial(
            _record_source_deploy,
            store,
            held,
            source,
            name,
            version_id,
            user,
            registry,
            request,
            record,
        )
    )
    held = held.model_copy(update=review_fields(record))
    await run_blocking(functools.partial(store.save_deploy, held, source))
    audit_resource_change(
        user.user_id,
        "schema",
        name,
        "deploy_held",
        details={"version": version_id, **(routing_audit_detail(record) or {})},
    )
    return held


# The actor a deploy run by the converge is recorded under.
_CONVERGE_ACTOR = AuthContext(user_id="engine")


@dataclass
class MergedDeploysPass:
    """What one :func:`converge_merged_deploys` pass did.

    Attributes:
        deployed: ``source@version`` for each deploy the pass ran.
        errors: ``source@version: reason`` for each deploy that failed, which the trigger runs again.
        waiting: What else is left to do. It waits for the next pass, because an error backs
            the trigger off, which holds up every other deploy.
        drift: The derived overlay writes the pass made to bring the apps in step with main.
        deleted: Each source gone from main whose deploy this pass took down.
    """

    deployed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    drift: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)


def has_deployed_table(source: Source) -> bool:
    """Whether main records *source* deployed at a version with a table of its own.

    A version that names no schema lands on the shared table, so it has nothing to deploy.
    """
    from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2

    version = source.versions.get(source.deployed_version or "")
    return version is not None and SchemaBuilderV2.version_snapshot_has_schema_files(version)


def _deploy_due(source: Source, doc: SourceDeployDocument | None) -> bool:
    """Whether the version main records *source* deployed at is still to be applied.

    A record left by an earlier source of the name can carry the same version, so its
    table's fingerprint has to match too. One cut short before its last save isn't applied.
    """
    if not has_deployed_table(source):
        return False
    if doc is None or doc.deployed_version != source.deployed_version:
        return True
    last = doc.versions.get(doc.deployed_version or "")
    made = table_fingerprint(source.versions[source.deployed_version or ""])
    return (last is not None and not last.applied) or doc.table not in (None, made)


def deploy_due(source: Source, store: SourceDeploymentStore) -> bool:
    """Whether this engine has yet to apply *source*, as far as a record it can read says."""
    try:
        return _deploy_due(source, store.load_deploy_document(source.source))
    except STORED_YAML_ERRORS:
        return has_deployed_table(source)


def table_made(settings: Any, source: Source) -> bool | None:
    """Whether *source* has its table or needs none of its own, None where that can't be told.

    ClickHouse is asked where this engine's record doesn't say so, since a record can be lost.
    """
    if not has_deployed_table(source):
        return True
    try:
        doc = SourceDeploymentStore.from_settings(settings).load_deploy_document(source.source)
        if doc is not None and doc.deployed_version is not None:
            return True
    except STORED_YAML_ERRORS:
        pass
    database = settings.clickhouse.effective_data_database
    try:
        return table_exists(ch_admin_client(settings), database, source.table_name)
    except Exception as exc:
        logger.warning("source table not looked up", source=source.source, error=str(exc))
        return None


@dataclass
class SourceWork:
    """What this engine's records still lack against the sources on main.

    Attributes:
        deploys: ``(source, version)`` for each version main records deployed.
        deletes: Each source with a record here that main no longer carries, bar the
            landing source.
        damaged: Each deploy record that can't be read, which the rest carry on without.
    """

    deploys: list[tuple[str, str]] = field(default_factory=list)
    deletes: list[str] = field(default_factory=list)
    damaged: list[str] = field(default_factory=list)


def source_work(registry: Any, store: SourceDeploymentStore) -> SourceWork:
    """Compare every source on main with this engine's deploy records."""
    work = SourceWork()
    docs: dict[str, SourceDeployDocument | None] = {}
    for name in store.recorded_names():
        try:
            docs[name] = store.load_deploy_document(name)
        except STORED_YAML_ERRORS as exc:
            work.damaged.append(name)
            logger.warning("deploy record not readable", source=name, error=str(exc))
    # A definition that fails to parse is still on main.
    on_main = set(registry.stored_names())
    for source in registry.get_all_sources():
        if source.source in work.damaged or registry.is_core(source.source):
            continue
        if _deploy_due(source, docs.get(source.source)):
            work.deploys.append((source.source, source.deployed_version or ""))
    # Main always stores the core sources, so an empty listing is a main not read.
    if on_main:
        # The next start seeds the landing source again, so its records stay.
        work.deletes = sorted({*docs, *work.damaged} - on_main - {landing_table_name()})
    return work


def _still_due(registry: Any, store: SourceDeploymentStore, name: str, version: str) -> bool:
    """Whether main still records *name* deployed at *version*, and it is still to be applied."""
    try:
        source = registry.get_source(name)
    except SourceNotFoundError, SourceUnreadableError:
        return False
    return source.deployed_version == version and _deploy_due(
        source, store.load_deploy_document(name)
    )


def _still_deleted(registry: Any, name: str, gc: Any) -> bool:
    """Whether the remote's main, as it is now, lacks *name*."""
    with contextlib.nullcontext(True) if gc is None else gc.repo.settled() as answered:
        return answered and not registry.source_exists(name)


async def _finish_deletes(
    request: Request,
    registry: Any,
    settings: Any,
    names: Collection[str],
) -> list[str]:
    """Take each source gone from main out of all_sources and Search, then drop its records.

    The deploy record goes last, so what fails or is cut short here is found on the next
    pass. The table and the topics stay, since both can hold data.

    Returns:
        The names with something left to take down.
    """
    store = SourceDeploymentStore.from_settings(settings)
    if names:
        await _rebuild_all_sources(
            registry=registry, settings=settings, sources=list(names), state=request.app.state
        )
    left: list[str] = []
    recorded = await run_blocking(store.recorded_names)
    for name in names:
        # A bulk delete may name one that never existed, in a form no source can have.
        try:
            if name in recorded:
                await run_blocking(functools.partial(store.retire_source_records, name))
            if not await _remove_hyperdx_source(request, name):
                left.append(name)
            elif name in recorded:
                await run_blocking(functools.partial(store.delete_source_records, name))
        except (OSError, *STORED_YAML_ERRORS) as exc:
            # The delete is on main, so the next pass finishes what this one can't.
            logger.warning("source records not cleared", source=name, error=load_fault(exc))
            left.append(name)
    return left


async def converge_merged_deploys(app: Any, *, deploys: bool = True) -> MergedDeploysPass:
    """Bring what runs into step with the sources on main.

    Each version main records deployed that this engine hasn't applied gets the deploy an
    API call runs: the DDL, the topics, the apps reconcile and the HyperDX source. Each
    source gone from main leaves Search and all_sources, keeping its table and its topics,
    and the derived overlays follow the sources. All of it is worked out from main and this
    engine's records, so the next pass finishes what this one can't.

    A held deploy or delete reaches main when its review merges, so one closed unmerged
    never runs. The overlays are compiled from the merged sources, so they commit to main
    naming the review in a ``DFE-Follows-Review`` trailer, and no second review opens.

    ``deploys`` False finishes the deletes alone, for an engine with no deploy repo,
    and does nothing once ``app.state.gitcrud`` is set.
    """
    outcome = MergedDeploysPass()
    if not deploys and getattr(app.state, "gitcrud", None) is not None:
        return outcome
    registry = get_source_registry_optional()
    if registry is None:
        return outcome
    settings = app.state.settings
    store = SourceDeploymentStore.from_settings(settings)
    # The deploy path reads request.app, the state the API's own requests carry, and the turn counts a held write by method.
    request = Request({"type": "http", "method": "POST", "app": app, "headers": []})

    work = await run_blocking(functools.partial(source_work, registry, store))
    outcome.waiting += [
        f"{name}: its deploy record can't be read"
        for name in work.damaged
        if name not in work.deletes
    ]
    for name, version in work.deploys if deploys else ():
        label = f"{name}@{version}"
        reviewed = registry.holds_writes_for_review
        try:
            async with background_write_turn(request):
                # A write that had the turn first may have moved the source to another version.
                due = functools.partial(_still_due, registry, store, name, version)
                if not await run_blocking(due):
                    continue
                await _execute_source_deploy(
                    name=name,
                    user=_CONVERGE_ACTOR,
                    registry=registry,
                    settings=settings,
                    request=request,
                    version=version,
                    dry_run=False,
                    follows_review=MergedReview(f"sources/{name}", version) if reviewed else None,
                    recorded=True,
                )
        except Exception as exc:
            logger.warning(
                "recorded source deploy not applied", source=name, version=version, error=str(exc)
            )
            outcome.errors.append(f"{label}: {exc}")
            continue
        logger.info("recorded source deploy applied", source=name, version=version)
        outcome.deployed.append(label)
    for name in work.deletes:
        try:
            async with background_write_turn(request):
                # A write that had the turn first may have taken the name, or finished the delete.
                gc = getattr(app.state, "gitcrud", None)
                if not await run_blocking(functools.partial(_still_deleted, registry, name, gc)):
                    continue
                left = await _finish_deletes(request, registry, settings, [name])
        except Exception as exc:
            logger.warning("source delete not finished", source=name, error=str(exc))
            outcome.errors.append(f"{name} delete: {exc}")
            continue
        if left:
            logger.warning("source delete not finished", source=name)
            outcome.waiting.append(f"{name} delete: its Search entry is still there")
            continue
        audit_resource_change(_CONVERGE_ACTOR.user_id, "source", name, "deleted")
        outcome.deleted.append(name)
    if getattr(app.state, "all_sources_stale", False):
        await _rebuild_all_sources(
            registry=registry, settings=settings, sources=[], state=app.state
        )
        if app.state.all_sources_stale:
            outcome.waiting.append("all_sources: not rebuilt yet")
    await _converge_derived_drift(app, request, registry, outcome)
    return outcome


async def _converge_derived_drift(
    app: Any, request: Request, registry: Any, outcome: MergedDeploysPass
) -> None:
    """Bring the derived overlays in step with main, committing any change directly.

    An overlay out of step with main, from a write the reconcile missed, is caught on
    the next tick. An unchanged overlay is no commit.
    """
    if getattr(app.state, "gitcrud", None) is None:
        return
    async with background_write_turn(request):
        apps = await run_blocking(
            functools.partial(reconcile_derived_apps, request, _CONVERGE_ACTOR, registry)
        )
    if apps.error is not None:
        logger.warning("derived drift not converged", error=apps.error)
        outcome.waiting.append(f"apps: {apps.error}")
    elif apps.changes:
        logger.info("derived drift converged", changes=apps.changes)
    outcome.drift = list(apps.changes)


def _topics_not_created(name: str, failed: list[tuple[str, str]]) -> ProblemError:
    """The 502 for a deploy whose source rides the bus and did not get every topic.

    Each reason is the one ``ensure_topics`` recorded, which names the broker's
    error code and never its text.
    """
    named = ", ".join(f"{topic} ({reason})" for topic, reason in failed)
    return ProblemError(
        502,
        f"Kafka topics not created for source '{name}', so it was not deployed: "
        f"{named}. Its table is in place. Deploy again once the broker takes the topics",
        code=TOPICS_NOT_CREATED,
        source=name,
        topics=[{"topic": topic, "reason": reason} for topic, reason in failed],
    )


async def _run_source_deploy_task(
    name: str,
    version: str | None,
    dry_run: bool,
    user: Any,
    registry: Any,
    settings: Any,
    request: Request,
    *,
    task,
) -> dict[str, Any]:
    """Background worker for one source deploy (bulk ``action=deploy``)."""
    label = f"{name}" + (f"@{version}" if version else "")
    task.set_progress(5, f"{'Planning' if dry_run else 'Deploying'} {label}")
    # One turn a source, so a long batch doesn't hold every other write off. A plan writes nothing.
    turn = contextlib.nullcontext() if dry_run else background_write_turn(request)
    try:
        async with turn:
            result = await _execute_source_deploy(
                name=name,
                user=user,
                registry=registry,
                settings=settings,
                request=request,
                version=version,
                dry_run=dry_run,
            )
    except ProblemError as exc:
        raise RuntimeError(str(exc)) from exc
    task.set_progress(100, f"{'Planned' if dry_run else 'Deployed'} {label}")
    return result.model_dump(mode="json")


@router.post(
    "/{name}/deploy",
    response_model=SchemaDeployResult,
    responses={
        409: {
            "description": (
                "The source is engine-owned and can't be deployed (code conflict), or a "
                "site writes the source and couldn't once this version is deployed "
                "(code source_bound, or setting_refused to a caller who may not list every site), "
                "which a dry run answers too"
            ),
        },
        502: {
            "description": (
                "A backing service refused the deploy: ClickHouse rejected the DDL, or "
                "the source rides the bus and the broker did not create its topics "
                "(code topics_not_created, naming each topic and the broker's error code), or "
                "ClickHouse did not take the source's access rules (code access_rules_not_applied)"
            ),
        },
    },
    dependencies=[Depends(require_action(scopes_dict["source_write"]))],
)
async def deploy_source_schema(
    name: str,
    user: CurrentUser,
    registry: SourceReg,
    settings: Settings,
    request: Request,
    dry_run: DryRun,
    version: str | None = Query(
        None, description="Source version id (defaults to the source's current version)"
    ),
) -> SchemaDeployResult:
    """Plan (``dry_run=true``) or deploy a source version's schema to ClickHouse.

    Runs the v2 YAML -> DDL pipeline. In plan mode the CREATE TABLE (+ any standard
    views) and validation errors are returned for review WITHOUT touching
    ClickHouse. In deploy mode the DDL is applied: an absent table is created, and
    an existing one gains the columns it lacks and moves to the version's TTL, so a
    re-deploy changes only what differs. The engine and the type of an existing
    column are left as created. A schema that failed validation is never deployed.
    A source on the bus transport whose Kafka topics the broker did not create is
    not marked deployed either, and the call answers 502 naming each topic.

    In production with ``DFE_ENGINE_GITOPS_MODE=team`` the deploy is held: the record
    goes to review with ``review_required``, and no table, topic, app or HyperDX
    source changes. The engine deploys the version within
    ``gitops.converge_interval_seconds`` of the review merging, and a review closed
    unmerged changes nothing.
    """
    return await _execute_source_deploy(
        name=name,
        user=user,
        registry=registry,
        settings=settings,
        request=request,
        version=version,
        dry_run=dry_run,
    )


class _AppliedSchema(NamedTuple):
    """A source version whose DDL has reached ClickHouse, and what it took."""

    source: Source
    version_id: str
    result: Any
    views: dict[str, str]
    statements_applied: int
    database: str
    ttl_change: TtlChange | None
    columns_added: tuple[str, ...] = ()
    views_skipped: tuple[str, ...] = ()


def _record_source_deploy(
    store: SourceDeploymentStore,
    deploy_result: SchemaDeployResult,
    source: Source,
    name: str,
    version_id: str,
    user: Any,
    registry: Any,
    request: Request,
    routing: ReviewRouting,
    *,
    follows_review: MergedReview | None = None,
    recorded: bool = False,
) -> AppsSync:
    """Record the deploy, mark the version deployed and reconcile the apps it makes live.

    A record production+team sends to review leaves main on the old version, so the
    apps are left as main has them until it merges. A version main already records
    is not written again, since that write would go to review too, and nor is one main
    ``recorded`` when the deploy was asked for. ``follows_review`` is the converge's, as
    :func:`reconcile_derived_apps` takes it.
    """
    # Applied waits for the caller's save after the apps reconcile: a reader polling it
    # would otherwise act on overlays that haven't landed.
    store.save_deploy(
        deploy_result.model_copy(update={"applied": False}),
        source,
        deployed=deploy_result.applied,
    )
    if source.deployed_version != version_id and not recorded:
        try:
            registry.set_deployed_version(
                name,
                version_id,
                created_by=user.user_id,
                description=f"source: deploy {name} version {version_id}",
                routing=routing,
            )
        except SourceValidationError as exc:
            _raise_save_validation_http(exc)
    if routing.review_required:
        return AppsSync(changes=[])

    # The receiver's rule for this source, the loader's table map and (for a
    # fetcher-based source) the fetcher instance are what make the deploy live.
    return reconcile_derived_apps(request, user, registry, follows_review=follows_review)


def _dry_run_table_moves(
    builder: Any, source: Source, version_id: str, result: Any, settings: Any
) -> tuple[TtlChange | None, SettingsChange | None, tuple[str, ...], str | None]:
    """The TTL, settings and column moves a deploy would make on the source's table, and why unknown.

    Only a deployed source has a table to move. The table is read within
    ``clickhouse.interactive_budget_seconds``; a ClickHouse that cannot be read
    leaves every move unknown and says so.
    """
    if source.deployed_version is None:
        return None, None, (), None
    db = settings.clickhouse.effective_data_database
    client = get_interactive_clickhouse_client(settings)
    try:
        live = live_tables(client, db).get(source.table_name)
        if live is None:
            return None, None, (), None
        settings_change = settings_change_for_table(builder, source, result, db=db, client=client)
        columns_added = columns_added_for_table(source, result, db=db, client=client)
    except SchemaApplyError as exc:
        return (
            None,
            None,
            (),
            hide_backend_text(
                _CH_UNREADABLE, exc, event="dry run: live table unreadable", source=source.source
            ),
        )
    ttl_change = ttl_change_for_table(builder, source, version_id, result, db=db, live=live.ttl)
    return ttl_change, settings_change, columns_added, None


def _plan_and_apply_ddl(
    builder: Any,
    source: Source,
    version_id: str,
    result: Any,
    *,
    ch: Any,
    db: str,
    name: str,
    platform: Any,
) -> tuple[DeployStatements, int]:
    """Plan a source version's DDL against the live table, then apply it.

    Returns:
        The plan, and how many of its statements ClickHouse took.

    Raises:
        ProblemError: 503 when ClickHouse could not be read, 502 when it rejected a statement.
    """
    try:
        planned = plan_deploy_statements(
            builder,
            source,
            version_id,
            result,
            db=db,
            ch_client=ch,
        )
    except SchemaApplyError as exc:
        raise _ch_unreadable(exc, name) from exc
    applied = 0
    try:
        # Through the applier, which creates the Replicated database every
        # replica holds rather than a plain one on the replica this connection reached.
        from dfe_engine.schema.applier import SchemaApplier

        SchemaApplier(ch, platform).ensure_database(db)
        for stmt in planned.statements:
            execute_ddl(ch, stmt)
            applied += 1
    except Exception as exc:
        raise backend_failure(
            502,
            "ddl_apply_error",
            f"ClickHouse rejected DDL after {applied} statement(s); the engine log has "
            "ClickHouse's reason",
            exc,
            event="source deploy: ClickHouse rejected DDL",
            source=name,
            applied=applied,
        ) from exc
    return planned, applied


def _refuse_invalid_schema(validation_errors: list[str]) -> None:
    """Refuse a deploy whose schema failed validation.

    Raises:
        ProblemError: 400 ``validation_failed`` naming each error.
    """
    if validation_errors:
        raise ProblemError(
            400,
            "schema has validation errors; fix them or use dry_run to review",
            code="validation_failed",
            errors=[ProblemFieldError(field="schema", detail=str(e)) for e in validation_errors],
        )


def planned_source_schema(
    name: str, registry: Any, settings: Any, version: str
) -> SchemaDeployResult:
    """Build and validate the schema a deploy of *version* would apply, applying nothing.

    Raises:
        ProblemError: 400 for a version with no schema, or one that doesn't build or validate.
    """
    planned = _apply_source_schema(name, registry, settings, version, True)
    if not isinstance(planned, SchemaDeployResult):
        raise TypeError("a dry run returns its result")
    _refuse_invalid_schema(planned.validation_errors)
    return planned


def _fence_source_table(
    ch: Any, database: str, source: Source, *, views: Iterable[str] = (), **how: Any
) -> None:
    """Put the tenant policy of a source's table and its *views*, by standard, in place.

    Raises:
        ProblemError: 502 ``access_rules_not_applied`` when the tenant setting was renamed
            under pinned users, or ClickHouse doesn't take the policy and the deployment
            isolates tenants.
    """
    from dfe_engine.governance.ch.bootstrap import tenant_isolation_enabled
    from dfe_engine.governance.ch.reconciler import TenantSettingRenamedError, fence_tables

    name = source.source
    try:
        tables = [source.table_name, *(f"{source.table_name}_{view}" for view in views)]
        fence_tables(ch._client, database=database, tables=tables, **how)
    except Exception as exc:
        logger.warning("Tenant fence not applied for a deploy", source=name, error=str(exc))
        renamed = isinstance(exc, TenantSettingRenamedError)
        if renamed or tenant_isolation_enabled():
            raise ProblemError(
                502,
                f"The access rules of source '{name}' can't be put in place, so it was not "
                f"deployed. {exc}"
                if renamed
                else f"ClickHouse didn't take the access rules of source '{name}', so it was not "
                "deployed. Deploy again once ClickHouse takes them",
                code=ACCESS_RULES_NOT_APPLIED,
                source=name,
            ) from exc


def _record_refused_deploy(
    store: SourceDeploymentStore,
    source: Source,
    version: str,
    ddl: str,
    reason: str,
    *,
    unfenced: Collection[str] = (),
) -> None:
    """Say on the deploy record of *version* why it was refused, keeping what was applied.

    A record that can't be written is logged, so the refusal is what the caller gets.
    """
    try:
        if unfenced:
            store.mark_views_unfenced(source, unfenced)
        held = store.load_deploy(source.source, version)
        record = (
            held.model_copy(update={"refused": reason})
            if held is not None
            else SchemaDeployResult(
                source_name=source.source,
                version=version,
                dry_run=False,
                applied=False,
                create_table=ddl,
                refused=reason,
            )
        )
        store.save_deploy(record, source, deployed=False)
    except (OSError, *STORED_YAML_ERRORS) as exc:
        logger.warning("refused deploy not recorded", source=source.source, error=str(exc))


def _apply_source_schema(
    name: str, registry: Any, settings: Any, version: str | None, dry_run: bool
) -> SchemaDeployResult | _AppliedSchema:
    """Build a source version's DDL and, unless a dry run, apply it to ClickHouse.

    A dry run returns its finished result. A deploy returns what the caller needs to
    ensure the topics and record the deploy.
    """
    from dfe_engine.schema.schema_builder_v2 import (
        SchemaBuildError,
        SchemaBuilderV2,
        inherited_builder_kwargs,
    )
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.source.type_registry import TypeRegistry, TypeRegistryError

    # Targets current: defaulting to the deployed version makes an unparameterised
    # deploy a no-op that can never advance.
    source, version_id = _resolve_source_version(registry, name, version, default_current=True)

    snap = source.versions[version_id]
    if not SchemaBuilderV2.version_snapshot_has_schema_files(snap):
        raise no_schema_error(name, version_id)

    # A deploy ends by recording the version, which a core source refuses, so refuse
    # it before any DDL or topic lands for a deploy that could never be recorded.
    if not dry_run and registry.is_core(name):
        _raise_save_validation_http(SourceCoreResourceError(action="deploy", source=name))
    try:
        registry.refuse_bound_deploy(source, version_id)
    except SourceValidationError as exc:
        _raise_save_validation_http(exc)
    if not dry_run:
        # The deploy writes this record after the DDL, so one that doesn't load stops it first.
        try:
            SourceDeploymentStore.from_settings(settings).load_deploy_document(source.source)
        except STORED_YAML_ERRORS as exc:
            raise UnreadableResourceError(
                f"source-deploys/{source.source}.yaml doesn't load"
            ) from exc

    # A deploy reaches ClickHouse before the build, so the platform is probed on the
    # server the DDL lands on. A dry run only reads ClickHouse, and takes the
    # platform the hostname names.
    from dfe_engine.schema.plan import platform_probe

    ch = None
    if not dry_run:
        from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
        from dfe_engine.settings import get_clickhouse_config

        try:
            ch = ClickHouseManager.get_instance(
                get_clickhouse_config(settings)
            ).get_clickhouse_client()
        except Exception as exc:
            raise _ch_unreadable(exc, name) from exc
    probe = platform_probe(settings, ch)
    platform = probe.platform

    builder = SchemaBuilderV2(
        TypeRegistry.default(),
        schemas_base_dir=settings.schemas.schemas_dir or None,
        derived_base_dir=derived_reference_root(settings),
        platform=platform,
        field_map_registry=get_field_map_registry_optional(),
        **inherited_builder_kwargs(settings),
    )
    try:
        result = builder.build_for_source_version(source, source_version=version_id)
    # Both, and neither is redundant: the builder re-raises a profile or meta_schema
    # SchemaLoadError as SchemaBuildError, so which one arrives depends on where
    # the load failed. TypeRegistryError is a profile type the registry does not know.
    # Narrowing to fewer answers 500 for the rest.
    except (SchemaBuildError, SchemaLoadError, TypeRegistryError) as exc:
        raise ProblemError(400, str(exc), code="build_error") from exc

    if not result.create_table_ddl:
        raise ProblemError(400, "no CREATE TABLE DDL was generated", code="no_ddl")

    views = dict(result.view_ddls or {})
    validation_errors = list(result.validation_errors or [])

    # Plan mode: hand the DDL + validation back for review. Never write to ClickHouse.
    if dry_run:
        ttl_change, settings_change, columns_added, live_table_error = _dry_run_table_moves(
            builder, source, version_id, result, settings
        )
        return SchemaDeployResult(
            source_name=name,
            version=version_id,
            dry_run=True,
            applied=False,
            create_table=result.create_table_ddl,
            views=views,
            validation_errors=validation_errors,
            ttl_change=ttl_change,
            settings_change=settings_change,
            columns_added=list(columns_added),
            live_table_error=live_table_error,
        )

    # Deploy mode: refuse to apply a schema that failed validation.
    _refuse_invalid_schema(validation_errors)

    # The schema phase's refusal, made here too: after the caller's own errors, which
    # need no server, and before the first statement reaches one.
    _require_replication(probe, name)
    db = settings.clickhouse.effective_data_database
    # The rules go in before the table they cover is made.
    org_scoped = any(column.name == "_org_id" for column in result.columns)
    store = SourceDeploymentStore.from_settings(settings)
    try:
        _fence_source_table(ch, db, source, ahead={source.table_name: org_scoped})
    except ProblemError as exc:
        _record_refused_deploy(
            store,
            source,
            version_id,
            result.create_table_ddl,
            exc.problem.detail or exc.problem.title,
        )
        raise
    # Planned under the lease too, so the columns it diffs against are the ones the DDL meets.
    try:
        with ddl_lease(
            ch, data_database=db, wait_seconds=settings.clickhouse.bootstrap_wait_seconds
        ):
            planned, applied = _plan_and_apply_ddl(
                builder, source, version_id, result, ch=ch, db=db, name=name, platform=platform
            )
            # Again now the columns are final, and for any table an earlier fence missed.
            try:
                _fence_source_table(ch, db, source, views=planned.views, with_unfenced=True)
            except ProblemError as exc:
                _record_refused_deploy(
                    store,
                    source,
                    version_id,
                    result.create_table_ddl,
                    exc.problem.detail or exc.problem.title,
                    unfenced=planned.views,
                )
                raise
            # Under the DDL's lease: a view converge must not read the views as they were.
            store.save_live_views(
                source,
                version_id,
                applied=planned.views,
                columns=[column.name for column in result.columns],
            )
    except SchemaLockBusyError as exc:
        raise ProblemError(
            503,
            "another schema apply held the ClickHouse schema lease for the whole "
            "wait, so retry once it finishes",
            code="schema_locked",
            holder=exc.holder,
        ) from exc
    except SchemaLockError as exc:
        raise _ch_unreadable(exc, name) from exc

    return _AppliedSchema(
        source,
        version_id,
        result,
        dict(planned.views),
        applied,
        db,
        planned.ttl_change,
        planned.columns_added,
        tuple(sorted(set(views) - set(planned.views))),
    )


@router.get(
    "/{name}",
    response_model=SourceDetailResponse,
    dependencies=[
        Depends(require_own_org_action(scopes_dict["source_read"])),
        Depends(require_source_in_held_orgs),
    ],
)
def get_source(name: str, user: CurrentUser, registry: SourceReg, settings: Settings):
    """Get a full source definition by name, including build/deploy per version."""
    try:
        source = registry.get_source(name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source {name!r} not found", code="not_found") from None
    store = SourceDeploymentStore.from_settings(settings)
    return _to_source_detail_response(source, store, settings)


@router.get(
    "/{name}/flow",
    openapi_extra=scalo_extra(verb="flow"),
    response_model=SourceFlowResponse,
    responses={
        422: {
            "description": (
                "The source's stages cannot be run as declared - the message names "
                "which stage refused and why"
            )
        },
    },
    dependencies=[
        Depends(require_own_org_action(scopes_dict["source_read"])),
        Depends(require_source_in_held_orgs),
    ],
)
def get_source_flow(name: str, user: CurrentUser, registry: SourceReg, settings: Settings):
    """The stages this source's records travel, resolved against this deployment.

    The console draws the flow from this rather than from the source's fields,
    for the same reason the compilers write from it: the topics, the endpoints
    and the instance running each stage follow from the source plus the
    deployment, and one resolver is what keeps the drawing and the deployed
    config the same answer.
    """
    source = _resolve_source(name, registry)
    try:
        return _flow_response(resolve_flow(source, settings))
    except FlowError as exc:
        raise ProblemError(422, str(exc), code="flow_error") from exc


@router.get(
    "/{name}/lag",
    openapi_extra=scalo_extra(verb="lag"),
    response_model=ExternalLagResponse,
    responses={
        422: {"description": "The source's transform is not the customer's own pipeline"},
    },
    dependencies=[
        Depends(require_own_org_action(scopes_dict["source_read"])),
        Depends(require_source_in_held_orgs),
    ],
)
async def get_external_lag(
    name: str, user: CurrentUser, registry: SourceReg, settings: Settings
) -> ExternalLagResponse:
    """How far the customer's own transform is behind on this source's landing topic.

    Read from the broker on each call. A broker that cannot be reached answers 200
    with nulls and the reason, because "no lag" and "could not look" call for
    opposite reactions.
    """
    from dfe_engine.kafka.contract import KafkaContractError
    from dfe_engine.kafka.topics import BROKER_UNREACHABLE, KAFKA_CONFIG_REJECTED, build_admin

    source = _resolve_source(name, registry)
    transform = source.version(source.current).transform
    if transform is None or transform.engine != EXTERNAL_ENGINE:
        raise ProblemError(
            422,
            f"source {name!r} has no external transform, so no consumer group of the "
            "customer's reads its landing topic",
            code="no_external_transform",
        )
    group = external_consumer_group(source.source)
    unread = ExternalLagResponse(
        source=source.source,
        consumer_group=group,
        topic=source.topic_land,
        lag=None,
        committed=None,
        state=None,
        members=None,
    )
    try:
        admin = build_admin(settings=settings)
        lag = await run_blocking(external_group_lag, source, admin)
    except KafkaContractError as exc:
        logger.warning("external lag not read; kafka config rejected", error=str(exc))
        return unread.model_copy(update={"error": KAFKA_CONFIG_REJECTED})
    except Exception as exc:  # any broker fault is reported, never raised to the console
        logger.warning("external lag not read; broker unreachable", error=str(exc))
        return unread.model_copy(update={"error": BROKER_UNREACHABLE})
    return unread.model_copy(
        update={
            "lag": lag.lag,
            "committed": lag.committed,
            "state": lag.state,
            "members": lag.members,
        }
    )


@router.get(
    "/{name}/signals",
    openapi_extra=scalo_extra(verb="signals"),
    response_model=SourceSignalsResponse,
    dependencies=[
        Depends(require_own_org_action(scopes_dict["source_read"])),
        Depends(require_source_in_held_orgs),
    ],
)
def get_source_signals(
    name: str,
    user: CurrentUser,
    request: Request,
    registry: SourceReg,
    settings: Settings,
    client: ClickHouseClient,
) -> SourceSignalsResponse:
    """Whether this source's records are arriving, and how fast.

    Reads the loader's per-table counter out of the otel tables over a bounded
    five-minute window, so the console can put a number beside a source without
    the operator opening Search. It answers 200 with nulls where the series is
    absent: a source that was only just defined has nothing to report, and that
    is not an error.
    """
    source = _resolve_source(name, registry)
    table, in_default = _landing_table(source)
    loaders = _deployed_loaders(request)
    try:
        signals = OperationalReader(
            client, settings.clickhouse.effective_data_database
        ).source_signals(table, loaders)
    except MetricsUnavailableError as exc:
        raise metrics_unavailable(exc) from exc
    return SourceSignalsResponse(
        source=source.source,
        table=table,
        landed_in_default=in_default,
        window_seconds=signals.window_seconds,
        records_per_min=signals.records_per_min,
        last_seen=(
            datetime.fromtimestamp(signals.last_seen_epoch, tz=UTC).isoformat()
            if signals.last_seen_epoch is not None
            else None
        ),
    )


@router.get(
    "/{name}/export",
    response_model=SourceBundle,
    openapi_extra=scalo_extra(verb="export"),
    response_model_exclude_none=True,
    dependencies=[
        Depends(require_own_org_action(scopes_dict["source_read"])),
        Depends(require_source_in_held_orgs),
    ],
)
def export_source(
    name: str,
    user: CurrentUser,
    registry: SourceReg,
    schema_registry: SchemaReg,
    version: str | None = Query(
        None, description="Version id to export; omitted takes the source's current"
    ),
) -> SourceBundle:
    """Export one source version as a bundle another deployment can import.

    The bundle carries the version's routing, schema and transform, each only
    where the source declares it, plus one document per meta schema the schema
    pins name. A pinned schema with ``resource_type: core`` travels as a
    REFERENCE and a version pin rather than a copy of its columns, so importing
    the bundle cannot fork the read-only definition dfe-schemas ships.
    """
    _resolve_source(name, registry)
    try:
        return build_source_bundle(registry, schema_registry, name, version=version)
    except ExchangeError as exc:
        raise_exchange_http(exc)


@router.put(
    "/{name}",
    response_model=SourceResponse,
    responses={
        409: {
            "description": (
                "Receiver match duplicates another enabled source (code match_conflict), "
                "an alias is another source's under the same profile (code alias_conflict), "
                "the source is engine-owned and no write path may change it (code conflict), "
                "or a site writes the source and couldn't after this change (code source_bound, "
                "or setting_refused to a caller who may not list every site)"
            ),
        },
        **_INVALID_RULE,
    },
    dependencies=[Depends(require_action(scopes_dict["source_write"]))],
)
def update_source(
    name: str,
    body: SourceWriteRequest,
    user: CurrentUser,
    registry: SourceReg,
    request: Request,
    response: Response,
):
    """Update a source from a flat revision body.

    Before the first deploy, edits update the working version in place. After deploy, a new
    major version is created only when ``current`` equals ``deployed_version`` and a
    table-shaping field changes: schema pins (``meta_schema``, ``meta_schema_version``,
    ``derived_schema``, ``additional_fields``), ``ttl_days``, ``engine``, common-header
    type/version, ``views``, or ``transform``. Draft versions (``current`` not deployed)
    update in place.

    Origin (receiver vs fetcher) cannot change, and a pinned ``meta_schema`` cannot be
    cleared: once a source owns its own table it cannot move back onto ``main``.

    A field the body omits keeps its stored value (``header``, ``schema``, ``views``,
    ``transform``, ``transport``, ``archive``, ``aliases``, ``compat_profiles``), and
    ``null``, ``[]`` or ``false`` clears it. ``compat_profiles: null`` returns the source
    to the deployment's profiles.

    A schema pin naming nothing is accepted here so a source can be written before
    its schema, while ``/sources/import`` refuses one because an exported bundle
    brings every schema it pins.
    """
    from dfe_engine.source.registry import SourceNotFoundError

    if not registry.source_exists(name):
        raise ProblemError(404, f"Source {name!r} not found", code="not_found")
    _refuse_unknown_fetched_org(request, body)

    routing = ReviewRouting()
    try:
        source = registry.update_source_from_write(
            name, body, created_by=user.user_id, routing=routing
        )
    except SourceNotFoundError:
        raise ProblemError(404, f"Source '{name}' not found", code="not_found") from None
    except SourceValidationError as e:
        _raise_save_validation_http(e)
    audit_resource_change(
        user.user_id, "source", source.source, "updated", routing_audit_detail(routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    if routing.review_required:
        return _source_response(source, message="updated", routing=routing)
    return _source_response(
        source, message="updated", apps=reconcile_derived_apps(request, user, registry)
    )


@router.patch(
    "/{name}",
    response_model=SourceResponse,
    responses={
        409: {
            "description": (
                "Enabling would duplicate another enabled source's receiver match (code "
                "match_conflict) or alias (code alias_conflict), the source is "
                "engine-owned and no write path may change it (code conflict), or the "
                "write would stop a site writing the source (code source_bound, "
                "or setting_refused to a caller who may not list every site)"
            ),
        },
        **_INVALID_RULE,
    },
    dependencies=[Depends(require_action(scopes_dict["source_write"]))],
)
def patch_source_enabled(
    name: str,
    body: SourceEnabledPatchRequest,
    user: CurrentUser,
    registry: SourceReg,
    request: Request,
    response: Response,
):
    """Set a source's lifecycle state without changing versioned configuration.

    Does not create a new source version. Activating may return ``409
    match_conflict`` if another non-disabled source already uses the same
    receiver match rule.
    """
    try:
        source = registry.get_source(name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source {name!r} not found", code="not_found") from None

    target = body.target_state()
    if source.state == target:
        return _source_response(source, message=target)

    updated = source.model_copy(update={"state": target})
    routing = ReviewRouting()
    try:
        saved = registry.save_source(
            updated,
            created_by=user.user_id,
            description=f"source: set {name} {target}",
            routing=routing,
        )
    except SourceValidationError as e:
        _raise_save_validation_http(e)

    audit_resource_change(
        user.user_id, "source", saved.source, target, routing_audit_detail(routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    if routing.review_required:
        return _source_response(saved, message=target, routing=routing)
    return _source_response(
        saved, message=target, apps=reconcile_derived_apps(request, user, registry)
    )


@router.delete(
    "/{name}",
    response_model=SourceDeleteResponse,
    responses={
        409: {
            "description": (
                "The source is engine-owned and no write path may delete it (code conflict), "
                "or a site writes the source (code source_bound, "
                "or setting_refused to a caller who may not list every site)"
            ),
        },
    },
    dependencies=[Depends(require_action(scopes_dict["source_delete"]))],
)
async def delete_source(
    name: str,
    user: CurrentUser,
    registry: SourceReg,
    settings: Settings,
    request: Request,
    response: Response,
) -> SourceDeleteResponse:
    """Delete a source by name. Its fetcher instance, receiver rule and topics go with it.

    Events still on those topics, sent but not loaded yet, are lost. The ClickHouse
    table and its rows stay. The all-sources dashboards stop counting them when the
    source had its own table, and still count its rows in a shared one.

    An engine-owned source -- the landing table's own -- is refused with 409
    ``conflict``, the same answer PUT and PATCH give.

    The answer reports the reconcile as a create or an update does: on a
    deployment that renders the app config itself, ``restart_required`` names the
    command that takes away the containers the source's instances ran in.

    A delete production+team sends to review answers ``review_required`` and
    touches nothing else: main still carries the source, so its records and Search
    source stay until the branch is merged. Its topics stay after that too.

    A stored source with a definition that no longer validates is deleted too. Its
    topics stay, because only the definition says which are its own, and ``message``
    says so. A file that is not a YAML mapping answers 409, because it could be an
    engine-owned source.
    """
    routing = ReviewRouting()
    source = await run_blocking(
        functools.partial(_delete_stored_source, name, user, registry, routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    if routing.review_required:
        audit_resource_change(
            user.user_id, "source", name, "deleted", routing_audit_detail(routing)
        )
        return SourceDeleteResponse(source=name, message=AWAITING_REVIEW, **review_fields(routing))
    # Off the event loop: the admin calls block for their full timeout when no
    # broker answers, which is the norm on the Kafka-less profile.
    topics_removed, topics_failed = (
        ([], [])
        if source is None
        else await asyncio.to_thread(_remove_source_topics, source, settings)
    )
    # Deleting a topic destroys what is on it, so it is attributable and belongs
    # in the audit record rather than only in a log line.
    audit_resource_change(
        user.user_id,
        "source",
        name,
        "deleted",
        details={"topics_removed": topics_removed, "topics_failed": topics_failed},
    )
    await _finish_deletes(request, registry, settings, [name])
    apps = await run_blocking(functools.partial(reconcile_derived_apps, request, user, registry))
    return SourceDeleteResponse(
        source=name,
        message="deleted" if source is not None else _DELETED_UNREADABLE,
        apps_synced=apps.changes,
        apps_sync_error=apps.error,
        restart_required=apps.restart_required,
    )


_DELETED_UNREADABLE = (
    "deleted, but any Kafka topics it had stay, because its stored definition can't be read"
)


def _delete_stored_source(
    name: str, user: Any, registry: Any, routing: ReviewRouting
) -> Source | None:
    """Delete one source from main, or 404. Its records stay for :func:`_finish_deletes`.

    Returns:
        The source as it was, None when its stored definition no longer parses.
    """
    try:
        source = registry.get_source(name)
    except SourceUnreadableError:
        source = None
    except SourceNotFoundError:
        raise ProblemError(404, f"Source {name!r} not found", code="not_found") from None
    try:
        registry.delete_source(name, created_by=user.user_id, expect=source, routing=routing)
    except SourceValidationError as e:
        _raise_save_validation_http(e)
    return source


@router.post(
    "/bulk",
    response_model=BulkActionResponse,
)
async def bulk_action(
    body: BulkActionRequest,
    user: CurrentUser,
    registry: SourceReg,
    settings: Settings,
    request: Request,
    response: Response,
):
    """Perform a bulk action on multiple sources.

    ``enable`` / ``disable`` / ``dormant`` / ``delete`` apply immediately.
    ``deploy`` submits one ``source:deploy`` background task per accepted source
    (poll ``GET /operations/{operation}``). Refused names land in ``failed``.
    Each action needs the permission its single call needs.

    Where the action would stop a site writing a source, that source comes back in
    ``failed[]`` with the code ``source_bound``, or ``setting_refused`` for a caller who may
    not list every site.

    An action that applies immediately reports the one reconcile it ends with, as
    a single-source write does.
    """
    needed = "source_delete" if body.action == "delete" else "source_write"
    check_action(request, user, scopes_dict[needed])
    action_to_state = {"enable": "active", "disable": "disabled", "dormant": "dormant"}
    if body.action not in (*action_to_state, "delete", "deploy"):
        raise ProblemError(
            422,
            f"Unknown action {body.action!r}. Must be: enable, disable, dormant, delete, deploy",
            code="validation_error",
        )
    if body.action == "deploy":
        response.status_code = 202
        bound = await run_blocking(functools.partial(_bound_deploys, body, registry))
        submitted = _submit_bulk_deploys(body, user, registry, settings, request, bound)
        set_review_headers(response, review_required=submitted.review_required, pr_url=None)
        return submitted

    routing = ReviewRouting()
    succeeded, failed, deleted, held = await run_blocking(
        functools.partial(
            _apply_bulk,
            body,
            action_to_state,
            user,
            registry,
            settings,
            routing,
            functools.partial(_bound_failure, request, user),
        )
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    if held:
        audit_resource_change(
            user.user_id, "source", ",".join(held), body.action, routing_audit_detail(routing)
        )

    apps = AppsSync(changes=[])
    if succeeded:
        audit_resource_change(user.user_id, "source", ",".join(succeeded), body.action)
        for source in deleted:
            # One pass per source: the delete is already done, and a broker that
            # cannot be reached must not cost the next source its cleanup.
            topics_removed, topics_failed = await asyncio.to_thread(
                _remove_source_topics, source, settings
            )
            audit_resource_change(
                user.user_id,
                "source",
                source.source,
                "deleted",
                details={"topics_removed": topics_removed, "topics_failed": topics_failed},
            )
        if body.action == "delete":
            await _finish_deletes(request, registry, settings, succeeded)
        apps = await run_blocking(
            functools.partial(reconcile_derived_apps, request, user, registry)
        )
    return BulkActionResponse(
        **review_fields(routing),
        action=body.action,
        succeeded=succeeded,
        awaiting_review=held,
        failed=failed,
        apps_synced=apps.changes,
        apps_sync_error=apps.error,
        restart_required=apps.restart_required,
    )


def _bound_deploys(
    body: BulkActionRequest, registry: Any
) -> dict[tuple[str, str | None], SourceBoundError]:
    """Each source and version of *body* whose deploy would stop a site writing the source."""
    bound: dict[tuple[str, str | None], SourceBoundError] = {}
    for item in body.sources:
        try:
            registry.refuse_cut_off_deploy(
                *_resolve_source_version(registry, item.source, item.version, default_current=True)
            )
        except SourceBoundError as exc:
            bound[item.source, item.version] = exc
        except Exception:  # fails again in the source's own task, which reports why
            continue
    return bound


def _submit_bulk_deploys(
    body: BulkActionRequest,
    user: Any,
    registry: Any,
    settings: Any,
    request: Request,
    bound: Mapping[tuple[str, str | None], SourceBoundError],
) -> BulkActionResponse:
    """Submit one ``source:deploy`` task per source that is there and not *bound*."""
    manager = request.app.state.task_manager
    deployments: list[BulkDeployTask] = []
    failed: list[dict[str, str]] = []
    awaiting_review: list[str] = []

    for item in body.sources:
        try:
            source = registry.get_source(item.source)
        except SourceNotFoundError:
            failed.append(
                {
                    "source": item.source,
                    "code": "not_found",
                    "error": f"Source '{item.source}' not found",
                }
            )
            continue
        except (SourceUnreadableError, InvalidNameError) as exc:
            failed.append({"source": item.source, "code": _failure_code(exc), "error": str(exc)})
            continue
        if item.version is not None and item.version not in source.versions:
            failed.append(
                {
                    "source": item.source,
                    "code": "not_found",
                    "error": f"Version '{item.version}' not found for source '{item.source}'",
                }
            )
            continue

        if refused := bound.get((item.source, item.version)):
            failed.append(_bound_failure(request, user, item.source, refused))
            continue

        try:
            info = manager.submit(
                _SOURCE_DEPLOY_TASK_KIND,
                _run_source_deploy_task,
                item.source,
                item.version,
                body.dry_run,
                user,
                registry,
                settings,
                request,
            )
        except TaskCapacityError as exc:
            failed.append({"source": item.source, "code": _failure_code(exc), "error": str(exc)})
            continue
        # A source this can't resolve fails in its own task, which reports why.
        with contextlib.suppress(ProblemError):
            if not body.dry_run and _held_version(registry, item.source, item.version):
                awaiting_review.append(item.source)
        deployments.append(
            BulkDeployTask(
                source=item.source,
                version=item.version,
                operation=f"operations/{info.id}",
                kind=info.kind,
            )
        )

    if deployments:
        audit_resource_change(
            user.user_id,
            "schema",
            ",".join(entry.source for entry in deployments),
            "bulk_deploy_submitted",
            details={
                "operations": [entry.operation for entry in deployments],
                "dry_run": body.dry_run,
            },
        )
    return BulkActionResponse(
        action="deploy",
        review_required=bool(awaiting_review),
        succeeded=[e.source for e in deployments if e.source not in awaiting_review],
        awaiting_review=awaiting_review,
        failed=failed,
        deployments=deployments,
    )


def _apply_bulk(
    body: BulkActionRequest,
    action_to_state: dict[str, str],
    user: Any,
    registry: Any,
    settings: Any,
    routing: ReviewRouting,
    bound_failure: Callable[[str, SourceBoundError], dict[str, str]],
) -> tuple[list[str], list[dict[str, str]], list[Source], list[str]]:
    """Apply a bulk action source by source.

    Returns the names done, the failures, the sources deleted, and the names whose
    write went to review, each of which is folded into *routing*.
    """
    succeeded: list[str] = []
    failed: list[dict[str, str]] = []
    deleted: list[Source] = []
    held: list[str] = []
    for item in body.sources:
        name = item.source
        one = ReviewRouting()
        try:
            if body.action == "delete":
                # Read before the delete, for the topics it owns.
                try:
                    stored = registry.get_source(name)
                except SourceNotFoundError, SourceUnreadableError:
                    stored = None
                registry.delete_source(name, created_by=user.user_id, expect=stored, routing=one)
                if stored is not None and not one.review_required:
                    deleted.append(stored)
            else:
                source = registry.get_source(name)
                updated = source.model_copy(update={"state": action_to_state[body.action]})
                registry.save_source(updated, created_by=user.user_id, routing=one)
            if one.review_required:
                routing.fold(one)
                held.append(name)
                continue
            succeeded.append(name)
        except SourceBoundError as e:
            failed.append(bound_failure(name, e))
        except Exception as e:
            code = _failure_code(e)
            # A refusal the registry composed is the caller's to read. Anything else may be
            # the deploy repo's own text.
            error = str(e)
            if code in ("internal_error", ErrorCode.FILE_UNREADABLE):
                error = hide_backend_text(
                    FILE_UNREADABLE_MESSAGE
                    if code == ErrorCode.FILE_UNREADABLE
                    else "the source could not be written; the engine log has the reason",
                    e,
                    event="bulk source action failed",
                    source=name,
                )
            failed.append({"source": name, "code": code, "error": error})
    return succeeded, failed, deleted, held


@router.post(
    "/reconcile-apps",
    response_model=AppsReconcileResponse,
    dependencies=[Depends(require_action(scopes_dict["source_write"]))],
)
def reconcile_apps(user: CurrentUser, registry: SourceReg, request: Request):
    """Bring the deploy repo's derived app state into step with the sources.

    Recompiles every stack-scoped routing block (receiver, loader, archiver) and
    deploys, syncs or removes the instances of every instance-scoped app (a fetcher
    per active fetcher-based source). Every source write does this on its own. This
    route is the retry when one reported ``apps_sync_error``, and the pass that
    deletes a stranded ``_load`` topic a deploy reported in ``topics_pending_removal``.
    """
    if getattr(request.app.state, "gitcrud", None) is None:
        raise ProblemError(503, "gitops is not enabled", code="not_configured")
    apps = reconcile_derived_apps(request, user, registry)
    if apps.error:
        raise ProblemError(502, apps.error, code="reconcile_failed", changes=apps.changes)
    return AppsReconcileResponse(
        changes=apps.changes,
        restart_required=apps.restart_required,
        topics_removed=apps.topics_removed,
        topics_pending_removal=apps.topics_pending_removal,
    )


@router.post(
    "/seed",
    response_model=SeedResponse,
    dependencies=[Depends(require_action(scopes_dict["source_write"]))],
)
def seed_sources(user: CurrentUser, registry: SourceReg):
    """Seed built-in default source definitions. Non-destructive (skips existing)."""
    count = registry.seed_builtin_sources(overwrite=False)
    audit_resource_change(user.user_id, "source", "all", "seeded")
    return SeedResponse(seeded=count)


@router.post(
    "/import",
    response_model=SourceImportResponse,
    status_code=201,
    responses={
        409: {
            "description": (
                "The source name already exists here, or a meta schema the bundle carries "
                "would land on an occupied path (code conflict)"
            ),
        },
    },
    dependencies=[Depends(require_action(scopes_dict["source_write"]))],
)
def import_source(
    body: SourceBundle,
    user: CurrentUser,
    registry: SourceReg,
    schema_registry: SchemaReg,
    request: Request,
    response: Response,
) -> SourceImportResponse:
    """Import a source bundle exported from another deployment.

    The bundle's meta-schema definitions are written first, then the source, both
    through their registries. A definition marked ``resource_type: core`` is
    resolved against what dfe-schemas already put here and never written, so the
    read-only schema is not forked.

    Every check runs before the first write: a bundle applied halfway would leave
    the source's schema pins with no definitions behind them. A schema pin, or a
    version it pins, that neither the bundle nor this deployment defines is a 422
    ``unresolved_reference``.
    """
    review = ReviewRouting()
    try:
        result = apply_source_bundle(
            registry,
            schema_registry,
            body,
            created_by=user.user_id,
            routing=review,
        )
    except ExchangeError as exc:
        raise_exchange_http(exc)

    if result.action == "resolved":
        return SourceImportResponse(**result.model_dump())

    audit_resource_change(
        user.user_id, "source", result.source, "created", routing_audit_detail(review)
    )
    set_review_headers(response, review_required=review.review_required, pr_url=review.first_pr_url)
    if review.review_required:
        return SourceImportResponse(**result.model_dump())
    apps = reconcile_derived_apps(request, user, registry)
    return SourceImportResponse(
        **result.model_dump(),
        apps_synced=apps.changes,
        apps_sync_error=apps.error,
        restart_required=apps.restart_required,
    )


# -- Helpers --


def _source_catalogue() -> source_catalogue_module.SourceCatalogue:
    """The installed catalogue, or a 502 whose detail goes to the engine log, not the caller."""
    try:
        return source_catalogue_module.source_catalogue()
    except ManifestError as exc:
        logger.error("Source catalogue unreadable", error=str(exc))
        raise ProblemError(
            502,
            "the source catalogue could not be read; the engine log has the reason",
            code="catalogue_error",
        ) from exc


def _to_catalogue_object(
    *, entry: source_catalogue_module.CatalogueEntry, settings: Any
) -> CatalogueEntryObject:
    """One catalogue entry as the console lists it, judged against the deployed transform and transport."""
    transform = entry.request.transform
    available = source_catalogue_module.variant_availability(transform=transform)
    refused = source_catalogue_module.intakes_refused_here(entry=entry, settings=settings)
    return CatalogueEntryObject(
        availability=available.state,
        availability_reason=available.reason,
        data_stream=entry.data_stream,
        dataset=entry.dataset,
        datasets=list(entry.datasets),
        default_intake=entry.default_intake,
        description=entry.request.description,
        display_name=entry.request.display_name,
        engine=transform.engine if transform else None,
        has_schema=entry.request.schema_config is not None,
        intakes=sorted(entry.intakes),
        name=entry.name,
        package=entry.package,
        runnable=entry.default_intake not in refused,
        runnable_intakes=sorted(set(entry.intakes) - set(refused)),
        runnable_reason=refused.get(entry.default_intake, ""),
        variant=transform.variant if transform else None,
        variants=list(entry.variants),
    )


def _resolve_source_version(
    registry: SourceReg,
    name: str,
    version: str | None,
    *,
    default_current: bool = False,
) -> tuple[Source, str]:
    """Resolve source and version id for schema operations."""
    try:
        source = registry.get_source(name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source '{name}' not found", code="not_found") from None

    if version:
        version_id = version
    elif default_current:
        version_id = source.current
    else:
        version_id = source.runtime_version_id()

    if version_id not in source.versions:
        raise ProblemError(
            404, f"Version '{version_id}' not found for source '{name}'", code="not_found"
        )
    return source, version_id


def _stored_record[T](load: Callable[[str, str], T], source_name: str, version_id: str) -> T | None:
    """The build or deploy record of a version, or None when its file doesn't load."""
    try:
        return load(source_name, version_id)
    except STORED_YAML_ERRORS as exc:
        logger.warning(
            "source record not readable",
            source=source_name,
            version=version_id,
            error=load_fault(exc),
        )
        return None


def _version_detail_from_snapshot(
    source_name: str,
    version_id: str,
    snap: SourceVersion,
    store: SourceDeploymentStore,
) -> SourceVersionDetail:
    build = _stored_record(store.load_build, source_name, version_id)
    deploy = _stored_record(store.load_deploy, source_name, version_id)
    return SourceVersionDetail(
        **snap.model_dump(mode="json"),
        source_build=_build_to_response(build) if build else None,
        source_deployment=deploy,
    )


def _build_to_response(artifact: SourceBuildArtifact) -> SchemaBuildResult:
    views = dict(artifact.view_ddls)
    ddl = None
    if artifact.create_table_ddl:
        ddl = DDLResult(
            source_name=artifact.source_name,
            create_table=artifact.create_table_ddl,
            views=views,
        )
    return SchemaBuildResult(
        source_name=artifact.source_name,
        version=artifact.version,
        columns=[],
        ddl=ddl,
        validation_errors=list(artifact.validation_errors),
        built_at=artifact.built_at,
        column_count=artifact.column_count,
    )


def _connection_model(
    source: Source, settings: Any, version_id: str | None = None
) -> ExternalConnectionModel | None:
    """The external connection block for *version_id*, the working version by default."""
    connection = external_connection(source, settings, version_id or source.current)
    if connection is None:
        return None
    return ExternalConnectionModel(
        role=connection.role,
        reads=connection.reads,
        writes=connection.writes,
        consumer_group=connection.group,
        bootstrap=connection.bootstrap,
        security_protocol=connection.security_protocol,
        sasl_mechanism=connection.sasl_mechanism,
        credential_ref=connection.credential_ref,
        org=connection.org,
        allowed_org_ids=list(connection.allowed_org_ids),
        allowed_sources=list(connection.allowed_sources),
        header_fields=[
            HeaderFieldModel(field=f.field, when_missing=f.when_missing, when_set=f.when_set)
            for f in header_fields()
        ],
        sample_record=sample_record(source),
    )


def _to_source_detail_response(
    source: Source,
    store: SourceDeploymentStore,
    settings: Any,
) -> SourceDetailResponse:
    versions: dict[str, SourceVersionDetail] = {}
    for version_id, snap in source.versions.items():
        versions[version_id] = _version_detail_from_snapshot(source.source, version_id, snap, store)
    return SourceDetailResponse(
        **source.model_dump(mode="json", exclude={"versions"}),
        versions=versions,
        connection=_connection_model(source, settings),
    )


def _plan_to_response(plan: SourcePlanArtifact) -> SourcePlanResponse:
    ddl = None
    if plan.create_table_ddl:
        ddl = DDLResult(
            source_name=plan.source_name,
            create_table=plan.create_table_ddl,
            views=dict(plan.view_ddls),
        )
    return SourcePlanResponse(
        source_name=plan.source_name,
        version=plan.version,
        planned_at=plan.planned_at,
        table_exists=plan.table_exists,
        validation_errors=list(plan.validation_errors),
        statements=list(plan.statements),
        ddl=ddl,
        ready=plan.ready,
        ready_reason=plan.ready_reason,
        ttl_change=plan.ttl_change,
    )


def _pin_landing_source_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the landing source (``main``) first. Other rows keep their order."""
    landing = [row for row in rows if row.get("source") == DEFAULT_LANDING_LABEL]
    rest = [row for row in rows if row.get("source") != DEFAULT_LANDING_LABEL]
    return landing + rest


def _to_summary(raw: dict[str, Any]) -> SourceSummaryObject:
    """Convert registry list row to ``SourceSummaryObject``."""
    return SourceSummaryObject(
        name=raw.get("source", ""),
        resource_type=raw.get("resource_type", "custom"),
        display_name=raw.get("display_name"),
        description=raw.get("description"),
        state=raw.get("state", "active"),
        enabled=raw.get("enabled", True),
        current=raw.get("current", "1.0.0"),
        deployed_version=raw.get("deployed_version"),
        versions=list(raw.get("versions") or []),
        updated_at=raw.get("updated_at") or "",
        header_type=raw.get("header_type"),
        has_transform=bool(raw.get("has_transform")),
        has_fetcher=bool(raw.get("has_fetcher")),
        origin=raw.get("origin"),
        current_table_topic_type=raw.get("current_table_topic_type", "main"),
        views=list(raw.get("views") or []),
    )


def _normalize_attribute(value: Any) -> list[str] | None:
    """Match meta-schema column ``attribute``: list[str] | None."""
    if value is None or value == [] or value == "":
        return None
    if isinstance(value, str):
        return [value]
    return list(value)


def _declared_cardinality(col: Any) -> Cardinality | None:
    """The cardinality *col* declares, with the retired attribute read as the value it names."""
    declared = getattr(col, "cardinality", None)
    if declared:
        return declared
    folded = fold_cardinality(None, getattr(col, "attribute", None))
    return "low" if folded == LOW_CARDINALITY else None


def _to_api_schema_column(col: Any) -> SchemaColumn:
    return SchemaColumn(
        name=col.name,
        type=col.type,
        use_case=getattr(col, "use_case", "") or "",
        attribute=_normalize_attribute(getattr(col, "attribute", None)),
        cardinality=_declared_cardinality(col),
        description=getattr(col, "comment", None) or getattr(col, "description", "") or "",
    )
