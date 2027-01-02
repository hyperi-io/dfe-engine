#  Project:      dfe-engine
#  File:         src/dfe_engine/api/mcp_server.py
#  Purpose:      The read-only MCP server at /mcp, generated from the API's own spec
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Serve the operations that opt in with ``McpHints()`` as MCP tools at ``/mcp``.

Every call runs through the API route as the caller, so the route's own checks decide.
Importing this module loads the MCP SDK, so :func:`dfe_engine.api.app.create_app`
imports it only when ``mcp.enabled`` is set.
"""

from contextvars import ContextVar

from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from mcp.server.auth.provider import AccessToken
from scalo.api import Problem, ProblemError, problem_response
from scalo.mcp import DEFAULT_CALL_TIMEOUT, McpServer, McpSpecError, mount, tools_from_spec
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dfe_engine.api.deps import accept_connector_key, get_current_user
from dfe_engine.clickhouse.all_sources import ALL_SOURCES_TIMESTAMP
from dfe_engine.query.direct_sql import longest_call_seconds
from dfe_engine.query.executor import view_timeout_ceiling
from dfe_engine.schema.core_schema import landing_table_name
from dfe_engine.settings import DFESettings

MCP_PATH = "/mcp"
_SQL_PATH = "/api/v1/queries/sql"

# What the audit trail records of a request. scalo.mcp forwards neither to a tool's route.
_AUDIT_HEADERS = frozenset({b"user-agent", b"x-request-id"})
_CALLER_HEADERS = _AUDIT_HEADERS | {b"authorization"}

# The request state that marks a tool's own call, holding its caller's audit headers.
_AUDIT_STATE = "mcp_audit_headers"

# The verifier is handed the token alone, and the audit trail needs the request it came on.
_mcp_request: ContextVar[Request] = ContextVar("mcp_request")


def _route_template(app: FastAPI, method: str, path: str) -> str | None:
    """The template of the route that serves *method* on *path*, or None where none does."""
    for route in iter_route_contexts(app.routes):
        pattern = getattr(route, "path_regex", None)
        if pattern and method in (route.methods or ()) and pattern.match(path):
            return route.path_format
    return None


class McpCallerMiddleware:
    """Carry the caller of a request to ``/mcp`` to the route each tool call runs.

    An API key sent as the bearer token is taken on ``/mcp`` and nowhere else.
    scalo.mcp copies the request's state to each tool call, so the key reaches the
    route the way an identity provider's reaches the SCIM routes. A tool call is
    answered by a tool's route, or 404.

    Args:
        app: The application this wraps.
        tools: Each tool's method and path template.
        max_answer_bytes: The largest answer a tool gives.
    """

    def __init__(
        self, app: ASGIApp, tools: frozenset[tuple[str, str]], max_answer_bytes: int
    ) -> None:
        self.app = app
        self.tools = tools
        self.max_answer_bytes = max_answer_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve a request to ``/mcp``, a tool's own call, or any other request unchanged."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["path"] != MCP_PATH:
            audit = (scope.get("state") or {}).get(_AUDIT_STATE)
            if audit is None:
                await self.app(scope, receive, send)
            else:
                await self._serve_tool(audit, scope, receive, send)
            return
        request = Request(scope)
        accept_connector_key(request)
        audit = [(name, value) for name, value in scope["headers"] if name in _AUDIT_HEADERS]
        setattr(request.state, _AUDIT_STATE, audit)
        held = _mcp_request.set(request)
        try:
            await self.app(scope, receive, send)
        finally:
            _mcp_request.reset(held)

    async def _serve_tool(
        self, audit: list[tuple[bytes, bytes]], scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Serve a tool's own call with the audit headers of the request that made it."""
        method, path = scope["method"], scope["path"]
        if (method, _route_template(scope["app"], method, path)) not in self.tools:
            problem = Problem(
                title="Not Found",
                status=404,
                detail=f"No tool serves {path}. Send a name that the matching list tool returns.",
                code="not_found",
            )
            await problem_response(problem)(scope, receive, send)
            return
        kept = [(name, value) for name, value in scope["headers"] if name not in _AUDIT_HEADERS]
        refused = False

        async def send_what_fits(message: Message) -> None:
            nonlocal refused
            if message["type"] == "http.response.start":
                size = int(Headers(raw=message["headers"]).get("content-length", 0))
                refused = size > self.max_answer_bytes
                if refused:
                    await problem_response(self._too_large(size))(scope, receive, send)
            if not refused:
                await send(message)

        await self.app({**scope, "headers": [*kept, *audit]}, receive, send_what_fits)

    def _too_large(self, size: int) -> Problem:
        return Problem(
            title="Unprocessable Content",
            status=422,
            detail=(
                f"The answer is {size} bytes and a tool gives at most {self.max_answer_bytes}: "
                "name fewer columns, aggregate, or send a smaller limit or page_size"
            ),
            code="answer_too_large",
        )


class CallerVerifier:
    """The MCP SDK's ``TokenVerifier``, answered by the check every API route makes."""

    async def verify_token(self, token: str) -> AccessToken | None:
        """Return the caller *token* signs in, or None for a token the API does not know.

        Raises:
            ProblemError: The API says why it refuses this caller, or could not check it.
        """
        scope = _mcp_request.get().scope
        headers = [(name, value) for name, value in scope["headers"] if name in _CALLER_HEADERS]
        try:
            user = await get_current_user(Request({**scope, "headers": headers}))
        except ProblemError as exc:
            if exc.status != 401:
                raise
            if str(exc).startswith("Invalid "):
                return None
            exc.headers["WWW-Authenticate"] = 'Bearer error="invalid_token"'
            raise
        return AccessToken(token=token, client_id=user.user_id, scopes=[])


def instructions(settings: DFESettings) -> str:
    """What an AI client is told before it calls a tool, from this deployment's settings."""
    views = settings.query_views
    timeout = min(views.default_timeout, view_timeout_ceiling(views))
    standard = settings.fieldmap.default_standard
    own_sql = (
        "Where no view answers, dfe_queries_sql runs one SELECT of your own, if the caller "
        "may, for as long as its group's tier allows: name the columns, aggregate, and send "
        "limit. "
        if views.direct_sql.enabled
        else ""
    )
    return (
        "DFE holds security and operations events in ClickHouse, one table per source. "
        "Every tool here only reads.\n\n"
        "Work in this order: dfe_sources_list to find the source, dfe_sources_columns_list "
        "for its fields, dfe_sources_sample_rows to see real values, then "
        "dfe_queries_views to find a query and dfe_queries_views_execute to run it. "
        f"{own_sql}"
        "Hunts are scheduled detections: dfe_hunts_executions_list says what each run found.\n\n"
        f"Always filter on time. _timestamp is when an event happened, {ALL_SOURCES_TIMESTAMP} "
        f"when it was loaded. Events with no source of their own stay in {landing_table_name()}. "
        f"Prefer {standard} field names, the standard this deployment's views use.\n\n"
        "Ask lists for response_format=basic and a small page_size. next_page_token gets the "
        f"next page. A view returns at most {views.default_limit} rows, or options.limit up to "
        f"{views.max_limit}, and stops after {timeout} seconds. Its rows come in one answer, so "
        "keep the limit small.\n\n"
        "You see only what the caller's groups and orgs allow: dfe_my_access says what that "
        "is. A 403, a limit or a quota answer is final, so don't retry it unchanged: narrow "
        "the time range or tell the user."
    )


def refuse_writes(app: FastAPI) -> None:
    """Stop an app whose spec would offer an AI client a tool that changes something.

    Raises:
        McpSpecError: An operation opted in without being read only.
    """
    writes = [tool.name for tool in tools_from_spec(app.openapi()) if not tool.read_only]
    if writes:
        raise McpSpecError(f"the MCP server is read only, so these may not opt in: {writes}")


def mount_mcp(app: FastAPI, settings: DFESettings) -> McpServer:
    """Serve the read-only MCP server on *app*, which already holds every route.

    Args:
        app: The application.
        settings: The engine's settings.

    Returns:
        The mounted server.

    Raises:
        McpSpecError: An operation that is not read only opted in.
        ValueError: ``api.jwt_issuer`` is not an absolute http(s) URL.
    """
    if not settings.query_views.direct_sql.enabled:
        # The server reads its tools from this same cached spec when the app starts.
        del app.openapi()["paths"][_SQL_PATH]["post"]["x-scalo"]["mcp"]
    refuse_writes(app)
    tools = frozenset((tool.method, tool.path) for tool in tools_from_spec(app.openapi()))
    # Innermost, so the client address and scheme are already the forwarded ones.
    app.user_middleware.append(
        Middleware(McpCallerMiddleware, tools=tools, max_answer_bytes=settings.mcp.max_answer_bytes)
    )
    return mount(
        app,
        path=MCP_PATH,
        instructions=instructions(settings),
        issuer=settings.api.jwt_issuer,
        token_verifier=CallerVerifier(),
        # A view or a statement may run to its own limit, so the call outlasts both.
        call_timeout=max(DEFAULT_CALL_TIMEOUT, longest_call_seconds(settings)),
    )
