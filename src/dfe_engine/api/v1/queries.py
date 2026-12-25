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

from __future__ import annotations

import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from scalo.api import ListParams, Page, ProblemError, paginate
from scalo.logger import logger
from scalo.resilience import ServiceUnavailable

from dfe_engine.api.deps import (
    CurrentUser,
    Settings,
    check_action,
    get_clickhouse_client,
    granted_bound_org,
    live_role_config,
    require_action,
    require_own_org_action,
)
from dfe_engine.api.errors import backend_failure
from dfe_engine.api.middleware.console_reads import read_under_budget
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.query.models import (
    QueryOptions,
    ViewDefinition,
    ViewExecuteRequest,
)

router = APIRouter(prefix="/queries", tags=["queries"])


class RawQueryRequest(BaseModel):
    """Request for raw query execution against a datasource adapter."""

    datasource: str = Field(
        ...,
        description="Datasource URI (e.g. 'clickhouse:default')",
        examples=["clickhouse:default"],
    )
    query: str = Field(
        ...,
        description="Query label or identifier",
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


# -- View catalog --------------------------------------------


@router.get(
    "/views",
    response_model=Page[ViewDefinition],
    dependencies=[Depends(require_action(scopes_dict["query_read"]))],
)
def list_views(
    query: ListParams,
    user: CurrentUser,
    executor: ViewExec,
    namespace: str | None = Query(None, description="Filter by namespace"),
) -> Page[ViewDefinition]:
    """List available parameterized views."""
    return paginate(executor.list_views(namespace=namespace), query, bound={"namespace": namespace})


@router.get(
    "/views/namespaces",
    response_model=Page[str],
    dependencies=[Depends(require_action(scopes_dict["query_read"]))],
)
def list_namespaces(
    query: ListParams,
    user: CurrentUser,
    executor: ViewExec,
) -> Page[str]:
    """List available view namespaces."""
    return paginate(executor._catalog.get_namespaces(), query)


@router.get(
    "/views/{label:path}",
    response_model=ViewDefinition,
    dependencies=[Depends(require_action(scopes_dict["query_read"]))],
)
def get_view(
    label: str,
    user: CurrentUser,
    executor: ViewExec,
) -> ViewDefinition:
    """Get a specific view definition with parameters and metadata."""
    try:
        return executor.get_view(label)
    except KeyError:
        raise ProblemError(404, f"View '{label}' not found", code="not_found")


# -- View execution ------------------------------------------


# The view routes are plain defs: their queries block, so FastAPI runs them off the event loop.
@router.post(
    "/views/{label:path}/execute",
    response_model=QueryResponse,
    dependencies=[
        Depends(require_own_org_action(scopes_dict["query_execute"])),
        Depends(read_under_budget),
    ],
)
def execute_view(
    label: str,
    body: ViewExecuteRequest,
    user: CurrentUser,
    executor: ViewExec,
    request: Request,
) -> QueryResponse:
    """Execute a parameterized view and return JSON results.

    The ``org_id`` parameter is always injected from the authenticated
    user's context -- it cannot be overridden by the client. It is the org the
    session's account is bound to, and a view taking it runs only when the caller's
    groups grant that org or it reads every org (``granted_bound_org``). Any other
    view needs ``query:execute`` at system scope.
    """
    from dfe_engine.query.executor import ViewExecutionError, ViewRequestError

    try:
        view_def = executor.get_view(label)
    except KeyError:
        raise ProblemError(404, f"View '{label}' not found", code="not_found")
    if view_def.tenant_isolated:
        granted_bound_org(request, user, scopes_dict["query_execute"])
    else:
        check_action(request, user, scopes_dict["query_execute"])
    try:
        result = executor.execute(
            label=label,
            params=body.params,
            auth=user,
            options=body.options,
            role_config=live_role_config(request),
        )
    except KeyError:
        raise ProblemError(404, f"View '{label}' not found", code="not_found")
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


# -- Raw query execution (absorbs query/endpoint.py) --------


@router.post(
    "/raw",
    response_model=QueryResponse,
    dependencies=[
        Depends(require_action(scopes_dict["raw_query_execute"])),
        Depends(read_under_budget),
    ],
)
def execute_raw_query(
    request: RawQueryRequest,
    user: CurrentUser,
    settings: Settings,
) -> QueryResponse:
    """Execute a raw query against a registered datasource adapter.

    This is the lower-level query path -- for ad-hoc queries against
    datasource adapters rather than parameterized views. The SQL runs as the
    engine's own ClickHouse user, so it requires ``raw_query:execute``, which no
    built-in role but ``admin`` holds, and ClickHouse runs it read-only.

    It returns at most ``options.limit`` rows, or ``query_views.default_limit``,
    capped at ``query_views.max_limit``, with ``has_more`` set when the query had
    more. The datasource stops reading past the cap.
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
        # Risk accepted: running caller SQL is this route's job. Only raw_query:execute reaches it and ClickHouse runs it with readonly=1.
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
    dependencies=[Depends(require_action(scopes_dict["query_read"]))],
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
