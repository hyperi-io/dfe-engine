#  Project:      dfe-engine
#  File:         src/dfe_engine/api/v1/queries.py
#  Purpose:      REST API for query execution via parameterized views
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Queries router -- parameterized view catalog + execution.

Absorbs the functionality of ``query/endpoint.py`` and adds:
- View catalog browsing (namespaces, definitions, parameters)
- Authenticated view execution with org_id injection
- JSON response format
"""

import time
import uuid
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx2
from clickhouse_connect.driver.exceptions import DatabaseError
from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticSerializationError
from scalo.api import (
    ListParams,
    ListView,
    McpHints,
    Page,
    ProblemError,
    View,
    paginate,
    scalo_extra,
)
from scalo.concurrency import run_blocking
from scalo.logger import logger
from scalo.resilience import ServiceUnavailable

from dfe_engine.api.ch_identity import IdentityRefusal, group_identity, read_password
from dfe_engine.api.deps import (
    CurrentUser,
    Settings,
    check_action,
    get_clickhouse_client,
    granted_bound_org,
    held_org_names,
    live_role_config,
    registered_orgs,
    require_action,
    require_own_org_action,
    require_platform_action,
    unreadable_orgs,
)
from dfe_engine.api.errors import backend_failure
from dfe_engine.api.middleware.console_reads import read_under_budget
from dfe_engine.auth.audit import audit_direct_sql
from dfe_engine.auth.jit import API_KEY_SUBJECT_PREFIX
from dfe_engine.auth.models import AuthContext
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.clickhouse.attribution import tags_context
from dfe_engine.clickhouse.errors import (
    ErrorCategory,
    caller_message,
    classify,
    is_identity_error,
    parse_code,
)
from dfe_engine.clickhouse.function_guard import CallNotPermittedError, UnreadableSqlError
from dfe_engine.governance.ch.bootstrap import tenant_isolation_enabled
from dfe_engine.orgs.registry import UnreadableOrgError
from dfe_engine.orgs.tenant_scope import tenant_ids_by_org
from dfe_engine.query.direct_sql import (
    DirectSqlSession,
    RowTooBigError,
    reason_without_sql,
    syntax_error_position,
)
from dfe_engine.query.models import (
    QueryOptions,
    ViewDefinition,
    ViewExecuteRequest,
)
from dfe_engine.query.org_statement import platform_only, refuse_for_all, reserved_setting

router = APIRouter(prefix="/queries", tags=["queries"])


class RawQueryRequest(BaseModel):
    """Request for a listing from a storage datasource."""

    datasource: str = Field(
        ...,
        description="Storage datasource URI, as s3:<bucket> or minio:<bucket>",
        examples=["s3:my-bucket"],
    )
    query: str = Field(
        ...,
        description="The prefix to list",
    )
    params: dict[str, Any] | None = Field(
        default=None,
        description="Query parameters",
    )
    options: QueryOptions | None = Field(
        default=None,
        description="Execution options (limit, timeout, etc.)",
    )


class QueryResponse(BaseModel):
    """JSON response for query execution."""

    rows: list[dict[str, Any]] = Field(description="Result rows")
    columns: list[str] = Field(description="Column names")
    row_count: int = Field(description="Number of rows returned")
    query_duration_ms: int = Field(description="Execution time in milliseconds")
    has_more: bool = Field(default=False, description="Whether more rows are available")
    next_offset: int | None = Field(default=None, description="Next offset for pagination")
    request_id: str | None = Field(default=None, description="Request correlation ID")


# -- Dependencies --------------------------------------------


def _require_view_executor(request: Request, settings: Settings):
    """The app's ViewExecutor, built on first use, or 503 when it cannot be built.

    Built on demand rather than at startup: the reader's password is minted by the
    startup reconcile, and ClickHouse may not be reachable when the app boots. A
    failed build is not kept, so the next request tries again.
    """
    state = request.app.state
    executor = getattr(state, "view_executor", None)
    if executor is not None:
        return executor

    from dfe_engine.query.datasources.clickhouse import RestrictedReaderUnavailableError
    from dfe_engine.query.executor import build_view_executor

    def build():
        if getattr(state, "view_executor", None) is None:
            state.view_executor = build_view_executor(settings)
        return state.view_executor

    try:
        return state.view_build.run(
            build, wait_seconds=settings.clickhouse.interactive_budget_seconds
        )
    except RestrictedReaderUnavailableError as exc:
        raise ProblemError(503, str(exc), code="reader_unprovisioned") from exc
    except ServiceUnavailable:
        raise
    except Exception as exc:
        logger.warning("view executor unavailable", error=str(exc))
        raise ProblemError(
            503,
            "Query engine not configured -- ClickHouse connection required",
            code="not_configured",
        ) from exc


ViewExec = Annotated[Any, Depends(_require_view_executor)]

ViewLabel = Annotated[
    str,
    Path(
        description=(
            "The view's name, such as dfe_v_analytics_user_activity, or its label, such as "
            "analytics/user_activity. An MCP tool takes the name only."
        )
    ),
]


def _view_not_found(label: str) -> ProblemError:
    return ProblemError(
        404, f"View '{label}' not found. List the views for the names there are.", code="not_found"
    )


def _listed_views(
    request: Request, user: AuthContext, executor: Any, namespace: str | None = None
) -> list[ViewDefinition]:
    """The views *user* may see: every one, or those that take ``org_id`` when it is held to its orgs."""
    found = executor.list_views(namespace=namespace)
    if held_org_names(request, user, scopes_dict["query_read"]) is None:
        return found
    return [view for view in found if view.tenant_isolated]


# -- View catalog --------------------------------------------


@router.get(
    "/views",
    openapi_extra=scalo_extra(mcp=McpHints()),
    response_model=Page[ViewDefinition],
    dependencies=[Depends(require_own_org_action(scopes_dict["query_read"]))],
)
def list_views(
    query: ListParams,
    user: CurrentUser,
    request: Request,
    executor: ViewExec,
    view: ListView,
    namespace: str | None = Query(None, description="Filter by namespace"),
) -> Page[ViewDefinition]:
    """List the query views: the saved, parameterized queries this deployment offers.

    Each has its name and the parameters it takes. The basic form leaves
    ``create_sql`` empty. Ask for the full form, or get the one view, to read its SQL.
    A caller held to its orgs sees only the views that take ``org_id``.
    """
    found = _listed_views(request, user, executor, namespace)
    if view is View.BASIC:
        found = [item.model_copy(update={"create_sql": ""}) for item in found]
    return paginate(found, query, bound={"namespace": namespace})


@router.get(
    "/views/namespaces",
    response_model=Page[str],
    dependencies=[Depends(require_own_org_action(scopes_dict["query_read"]))],
)
def list_namespaces(
    query: ListParams,
    user: CurrentUser,
    request: Request,
    executor: ViewExec,
) -> Page[str]:
    """List the namespaces of the views the caller may see."""
    return paginate(
        sorted({view.namespace for view in _listed_views(request, user, executor)}), query
    )


@router.get(
    "/views/{label:path}",
    openapi_extra=scalo_extra(mcp=McpHints()),
    response_model=ViewDefinition,
    dependencies=[Depends(require_own_org_action(scopes_dict["query_read"]))],
)
def get_view(
    label: ViewLabel,
    user: CurrentUser,
    request: Request,
    executor: ViewExec,
) -> ViewDefinition:
    """Get one query view: its SQL, and each parameter's name, type and allowed values."""
    try:
        found = executor.get_view(label)
    except KeyError:
        raise _view_not_found(label)
    held = held_org_names(request, user, scopes_dict["query_read"])
    if held is not None and not found.tenant_isolated:
        raise _view_not_found(label)
    return found


# -- View execution ------------------------------------------


def _one_tenant_id(request: Request, org: str) -> str | None:
    """The ``_org_id`` value *org*'s rows carry, or None for an org with no record.

    Raises:
        ProblemError: 409 ``several_tenant_ids`` for an org with more than one, as a view reads one.
        UnreadableOrgError: The org's file does not load, so its tenant id is unknown.
    """
    if org in unreadable_orgs(request):
        raise UnreadableOrgError([org])
    ids = tenant_ids_by_org([org], registered_orgs(request)).get(org, [])
    if len(ids) > 1:
        raise ProblemError(
            409,
            f"A view reads one tenant id and org '{org}' has {len(ids)}, so no view that takes "
            "org_id runs for it. Don't retry: an administrator sets the org's tenant ids.",
            code="several_tenant_ids",
        )
    return ids[0] if ids else None


# The view routes are plain defs: their queries block, so FastAPI runs them off the event loop.
@router.post(
    "/views/{label:path}/execute",
    openapi_extra=scalo_extra(read_only=True, mcp=McpHints()),
    response_model=QueryResponse,
    dependencies=[
        Depends(require_own_org_action(scopes_dict["query_execute"])),
        Depends(read_under_budget),
    ],
)
def execute_view(
    label: ViewLabel,
    body: ViewExecuteRequest,
    user: CurrentUser,
    executor: ViewExec,
    request: Request,
) -> QueryResponse:
    """Run one query view and return its rows. It only reads.

    Send ``params`` with a value for each parameter the view declares, except the
    reserved ones. ``org_id`` is always the caller's own org, whatever is sent. Send
    ``options.limit`` to keep the answer small. ``has_more`` says the answer filled its
    limit, so there may be more rows, and ``next_offset`` is the ``options.offset`` that
    gets them. Where ``next_offset`` is null, narrow the time range or raise
    ``options.limit``.

    A view that takes ``org_id`` needs a caller bound to an org its groups grant. Any
    other view needs the ``admin`` role.
    """
    from dfe_engine.query.executor import ViewExecutionError, ViewRequestError

    try:
        view_def = executor.get_view(label)
    except KeyError:
        raise _view_not_found(label)
    tenant_id = None
    if view_def.tenant_isolated:
        org = granted_bound_org(request, user, scopes_dict["query_execute"])
        tenant_id = _one_tenant_id(request, org)
    else:
        if held_org_names(request, user, scopes_dict["query_execute"]) is not None:
            raise _view_not_found(label)
        check_action(request, user, scopes_dict["query_execute"])
    try:
        result = executor.execute(
            label=view_def.label,
            params=body.params,
            auth=user,
            options=body.options,
            role_config=live_role_config(request),
            tenant_id=tenant_id,
        )
    except KeyError:
        raise _view_not_found(label)
    except ViewRequestError as exc:
        raise ProblemError(400, str(exc), code="invalid_options")
    except ViewExecutionError as exc:
        raise backend_failure(
            500,
            "query_error",
            f"View '{label}' failed to execute; the engine log has ClickHouse's reason",
            exc,
            event="View execution failed",
            label=label,
        ) from exc

    meta = result.metadata
    return QueryResponse(
        rows=result.rows,
        columns=result.columns,
        row_count=meta.row_count,
        query_duration_ms=meta.query_duration_ms,
        has_more=meta.has_more,
        next_offset=meta.next_offset,
        request_id=meta.request_id,
    )


# -- Direct SQL ----------------------------------------------

# httpx2 takes a query string of 65,536 characters, and the engine's own part needs room.
_MAX_PARAMETER_BYTES = 57_344
_SYNTAX_ERROR = 62
_QUOTA_EXCEEDED = 201
# SETTING_CONSTRAINT_VIOLATION and SET_NON_GRANTED_ROLE, beside the codes classed as access.
_DENIED_CODES = frozenset({452, 512})


class DirectSqlRequest(BaseModel):
    """One read-only statement, and the values and row limit it runs with."""

    model_config = ConfigDict(extra="forbid")

    sql: str = Field(
        min_length=1,
        max_length=262_144,
        description="One ClickHouse statement with no FORMAT clause. ClickHouse runs reads alone",
        examples=["SELECT count() FROM main WHERE _timestamp > {since:DateTime64}"],
    )
    parameters: dict[Annotated[str, Field(pattern=r"^[A-Za-z_]\w*$")], bool | int | float | str] = (
        Field(
            default_factory=dict,
            description=(
                "Values for the statement's {name:Type} placeholders, by name. At most "
                f"{_MAX_PARAMETER_BYTES} bytes in all once URL-encoded: put a longer list in the SQL"
            ),
        )
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Most rows to return: query_views.default_limit where unset, and never more than "
            "query_views.max_limit"
        ),
    )

    @field_validator("parameters")
    @classmethod
    def _fits_a_url(cls, parameters: dict[str, Any]) -> dict[str, Any]:
        size = len(urlencode({f"param_{k}": _parameter(v) for k, v in parameters.items()}))
        if size > _MAX_PARAMETER_BYTES:
            raise ValueError(
                f"the parameters are {size} bytes once URL-encoded, over the limit of "
                f"{_MAX_PARAMETER_BYTES}: put a long list in the SQL"
            )
        return parameters


class DirectSqlResponse(QueryResponse):
    """The rows, and whose ClickHouse user read them."""

    group: str = Field(description="The group whose ClickHouse user ran the SQL")
    org: str = Field(description="The org that user reads, empty for the whole platform")
    tier: str = Field(description="The ClickHouse tier whose limits and quota applied")


def _parameter(value: str | float) -> str:
    """A parameter as ClickHouse reads it from text, where a backslash opens an escape."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def _quota_person(user_id: str) -> str:
    """Whose quota count a statement adds to.

    An API key names no person, so the keys of one group share one count and a second
    key buys no second quota.
    """
    return API_KEY_SUBJECT_PREFIX if user_id.startswith(API_KEY_SUBJECT_PREFIX) else user_id


def _syntax_problem(exc: DatabaseError, sql: str, extra: dict[str, Any]) -> ProblemError:
    """A syntax error's place in *sql*, without ClickHouse's text, which can quote a row."""
    message = f"ClickHouse stopped with SYNTAX_ERROR (code {_SYNTAX_ERROR})"
    position = syntax_error_position(str(exc), sql)
    if position is not None:
        before = sql[: position - 1]
        line = before.count("\n") + 1
        column = position - 1 - before.rfind("\n")
        message += f" at position {position} (line {line}, column {column})"
        extra |= {"position": position, "line": line, "column": column}
    message += ". Send one statement"
    return ProblemError(400, message, code="syntax_error", **extra)


def _clickhouse_stopped(exc: DatabaseError, sql: str, query_id: str, *, sent: bool) -> ProblemError:
    """What a caller is told of a failure, with the reason logged.

    *sent* is False for a failure before the caller's own statement went out.
    """
    code = parse_code(exc)
    extra: dict[str, Any] = {"clickhouse_code": code, "clickhouse_error": exc.name}
    extra["request_id"] = query_id
    if sent and code == _SYNTAX_ERROR:
        return _syntax_problem(exc, sql, extra)
    logger.warning(
        "direct SQL stopped by ClickHouse", query_id=query_id, error=reason_without_sql(exc)
    )
    category = classify(exc)
    if code == _QUOTA_EXCEEDED:
        status, problem = 429, "quota_exceeded"
    elif category is ErrorCategory.RATE_LIMITED:
        status, problem = 429, "clickhouse_busy"
    # A failure with no code of ClickHouse's own came from a proxy, or a result cut short.
    elif category is ErrorCategory.CONNECTION or code is None or not sent:
        status, problem = 503, "clickhouse_unreachable"
    elif category is ErrorCategory.ACCESS or code in _DENIED_CODES:
        status, problem = 403, "clickhouse_denied"
    elif category in (ErrorCategory.RESOURCE_LIMIT, ErrorCategory.TIMEOUT):
        status, problem = 422, "limit_exceeded"
    else:
        status, problem = 400, "query_error"
    return ProblemError(status, caller_message(exc), code=problem, **extra)


@router.post(
    "/sql",
    openapi_extra=scalo_extra(read_only=True, mcp=McpHints()),
    response_model=DirectSqlResponse,
    summary="Run Read-Only SQL",
    dependencies=[Depends(require_own_org_action(scopes_dict["query_direct"]))],
)
async def execute_direct_sql(
    body: DirectSqlRequest, request: Request, user: CurrentUser, settings: Settings
) -> Response:
    """Run the caller's own read-only SQL as its group's ClickHouse user.

    The group that grants ``query:direct`` names the user, and ClickHouse holds that user
    to reads, to its org's rows, and to its tier's limits and quota. Each person has a
    quota count of their own, and the API keys of one group share one. An error says what
    to change, with ClickHouse's own code in ``clickhouse_code``.

    ``SETTINGS``, ``EXPLAIN``, ``SAMPLE``, ``system.tables``, ``information_schema``, table
    functions that read stored data, and virtual columns that count rows need a group that
    covers the whole platform.

    Off unless ``query_views.direct_sql.enabled`` is set.
    """
    views = settings.query_views
    if not views.direct_sql.enabled:
        raise ProblemError(
            403,
            "Direct SQL is turned off here: run a query view, or ask an operator to set "
            "query_views.direct_sql.enabled",
            code="direct_sql_disabled",
        )
    if not tenant_isolation_enabled():
        raise ProblemError(
            503,
            "Direct SQL runs as a group's ClickHouse user, which is kept to its org only while "
            "tenant isolation is on: ask an operator to turn it on",
            code="group_unprovisioned",
        )
    identity = await run_blocking(lambda: group_identity(request, user))
    if isinstance(identity, IdentityRefusal):
        raise ProblemError(403, identity.message, code=identity.code)
    if not identity.platform:
        try:
            refusal = await run_blocking(lambda: platform_only(body.sql))
        except UnreadableSqlError as exc:
            raise ProblemError(400, str(exc), code="syntax_error") from exc
        if refusal is not None:
            raise ProblemError(403, refusal, code="platform_only")
    try:
        await run_blocking(lambda: refuse_for_all(body.sql))
        reserved = await run_blocking(lambda: reserved_setting(body.sql))
    except UnreadableSqlError as exc:
        raise ProblemError(400, str(exc), code="syntax_error") from exc
    except CallNotPermittedError as exc:
        raise ProblemError(400, str(exc), code="not_permitted") from exc
    if reserved is not None:
        raise ProblemError(400, reserved, code="reserved_setting")
    not_ready = ProblemError(
        503,
        f"The ClickHouse user of group '{identity.name}' is not ready yet: try again in a minute",
        code="group_unprovisioned",
    )
    password = await read_password(request, identity)
    if not password:
        raise not_ready

    query_id = str(uuid.uuid4())
    start = time.perf_counter()

    def waited_ms() -> int:
        return int((time.perf_counter() - start) * 1000)

    session = DirectSqlSession(
        settings=settings,
        username=identity.username,
        password=password,
        quota_key=f"{identity.username}:{_quota_person(user.user_id)}",
    )
    sent = False
    row_count = 0
    outcome = "cancelled"
    clickhouse_code = None
    try:
        with tags_context(user=user.user_id, tenant_id=identity.org or None, id=query_id):
            facts = await session.facts()
            # A changed group keeps its old ClickHouse user until the next reconcile.
            if not identity.is_held(
                roles=facts.roles, readonly=facts.readonly, pin=facts.tenant_pin
            ):
                raise not_ready
            sent = True
            result = await session.run(
                body.sql,
                limit=min(body.limit or views.default_limit, views.max_limit),
                parameters={name: _parameter(value) for name, value in body.parameters.items()},
                query_id=query_id,
                max_execution_time=min(
                    facts.max_execution_time or views.max_timeout, views.max_timeout
                ),
            )
        answer = DirectSqlResponse(
            rows=result.rows,
            columns=result.columns,
            row_count=len(result.rows),
            query_duration_ms=waited_ms(),
            has_more=result.has_more,
            request_id=query_id,
            group=identity.name,
            org=identity.org,
            tier=identity.tier,
        )
        content = await run_blocking(answer.model_dump_json)
        row_count, outcome = answer.row_count, "ok"
    except DatabaseError as exc:
        if not sent and is_identity_error(exc):
            raise not_ready from exc
        clickhouse_code = parse_code(exc)
        problem = _clickhouse_stopped(exc, body.sql, query_id, sent=sent)
        outcome = problem.problem.code
        raise problem from exc
    except RowTooBigError as exc:
        outcome = "limit_exceeded"
        raise ProblemError(
            422,
            f"The first row is over {views.direct_sql.max_result_bytes} bytes: select fewer columns",
            code="limit_exceeded",
        ) from exc
    except (RecursionError, PydanticSerializationError) as exc:
        outcome = "result_too_deep"
        raise ProblemError(
            422,
            "The result holds a value nested too deeply to return: select parts of it, or "
            "turn it to text with toJSONString",
            code="result_too_deep",
        ) from exc
    except httpx2.TransportError as exc:
        outcome = "clickhouse_unreachable"
        raise backend_failure(
            503,
            "clickhouse_unreachable",
            "ClickHouse could not be reached, or stopped answering",
            exc,
            event="direct SQL got no answer",
            query_id=query_id,
        ) from exc
    finally:
        # A cancelled request ends here too.
        if sent:
            audit_direct_sql(
                user.user_id,
                group=identity.name,
                org=identity.org,
                clickhouse_user=identity.username,
                query_id=query_id,
                duration_ms=waited_ms(),
                row_count=row_count,
                outcome=outcome,
                clickhouse_code=clickhouse_code,
            )
    return Response(content, media_type="application/json")


# -- Raw query execution (absorbs query/endpoint.py) --------


@router.post(
    "/raw",
    response_model=QueryResponse,
    dependencies=[Depends(require_action(scopes_dict["raw_query_execute"]))],
)
def execute_raw_query(
    request: RawQueryRequest,
    user: CurrentUser,
    settings: Settings,
) -> QueryResponse:
    """List the objects under a prefix of a storage datasource.

    It runs no SQL: a query view or ``POST /queries/sql`` reads ClickHouse. It needs
    ``raw_query:execute``, which no built-in role but ``admin`` holds.

    It returns at most ``options.limit`` rows, or ``query_views.default_limit``,
    capped at ``query_views.max_limit``, with ``has_more`` set when there were more.
    """
    from dfe_engine.query.datasources import get_adapter

    try:
        adapter = get_adapter(request.datasource)
    except ValueError as exc:
        raise ProblemError(400, str(exc), code="invalid_datasource")

    options = request.options or QueryOptions()
    timeout = options.timeout_seconds or 30
    views = settings.query_views
    limit = min(options.limit or views.default_limit, views.max_limit)

    start = time.perf_counter()

    try:
        # Risk accepted: a storage adapter lists a prefix and runs no SQL.
        # nosemgrep: python.django.security.injection.sql.sql-injection-using-db-cursor-execute.sql-injection-db-cursor-execute
        rows, columns = adapter.execute(request.query, request.params, timeout, limit + 1)
    except ServiceUnavailable:
        # The app's handler answers 503.
        raise
    except Exception as exc:
        raise backend_failure(
            500,
            "query_error",
            "The query failed; the engine log has the datasource's reason",
            exc,
            event="Raw query failed",
            datasource=request.datasource,
        ) from exc

    duration_ms = int((time.perf_counter() - start) * 1000)

    has_more = len(rows) > limit
    rows = rows[:limit]
    return QueryResponse(
        rows=rows,
        columns=columns,
        row_count=len(rows),
        query_duration_ms=duration_ms,
        has_more=has_more,
    )


# -- Query cost leaderboard (query_log_archive) -------------


class CostLeaderboardRow(BaseModel):
    """One cost consumer in the leaderboard (grouped by attribution id)."""

    id: str = Field(description="Attribution id (the hunt id for feature='hunts')")
    feature: str
    tenant_id: str = ""
    queries: int = Field(description="Number of queries")
    read_rows: int
    read_bytes: int
    duration_ms: int
    peak_memory: int


@router.get(
    "/cost-leaderboard",
    response_model=Page[CostLeaderboardRow],
    dependencies=[Depends(require_platform_action(scopes_dict["query_read"]))],
)
def query_cost_leaderboard(
    query: ListParams,
    user: CurrentUser,
    settings: Settings,
    feature: str = Query("hunts", description="Attribution feature to rank (e.g. 'hunts')"),
    days: int = Query(7, ge=1, le=365, description="Lookback window in days"),
    limit: int = Query(50, ge=1, le=500, description="Max rows"),
) -> Page[CostLeaderboardRow]:
    """Top query-cost consumers from ``dfe.query_log_archive``, heaviest first.

    Groups by the attribution id (the hunt id for feature='hunts') and returns the
    query count + summed read rows/bytes + duration + peak memory. Reads the MV the
    CH wrapper's log_comment attribution feeds - returns [] until it has data.
    """
    from dfe_engine.clickhouse import query_log_archive

    try:
        rows = query_log_archive.cost_leaderboard(
            get_clickhouse_client(settings),
            feature=feature,
            days=days,
            limit=limit,
            database=settings.clickhouse.effective_data_database,
        )
    except Exception as exc:
        raise backend_failure(
            503,
            "not_available",
            "cost leaderboard unavailable; the engine log has the reason",
            exc,
            event="cost leaderboard query failed",
        ) from exc
    return paginate(
        [CostLeaderboardRow(**row) for row in rows],
        query,
        bound={"feature": feature, "days": days, "limit": limit},
    )
