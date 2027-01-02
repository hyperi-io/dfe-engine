#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_mcp_server.py
#  Purpose:      The MCP server is off by default, read only, and answers as its caller
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The MCP server at ``/mcp``: when it is served, who it answers and what it offers."""

import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scalo.api import McpHints, scalo_extra
from scalo.mcp import McpSpecError, tools_from_spec

from dfe_engine import settings as settings_module
from dfe_engine.api import mcp_server
from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries, get_clickhouse_client
from dfe_engine.api.mcp_server import instructions, refuse_writes
from dfe_engine.auth.bootstrap import admin_account_name
from dfe_engine.query.catalog import ViewCatalog
from dfe_engine.query.direct_sql import _GRACE_SECONDS
from dfe_engine.query.executor import ViewExecutor
from dfe_engine.settings import (
    DFESettings,
    DirectSqlSettings,
    HuntsSettings,
    MCPSettings,
    QueryViewSettings,
)
from tests.support.accounts import admin_on_its_own_password, session_token
from tests.support.held_callers import define_role
from tests.support.reauth import waive_reauth
from tests.unit.test_api.test_json_promotion import NOMETA_SOURCE, make_api_settings
from tests.unit.test_api.test_schema_rows_org_scope import _Rows
from tests.unit.test_query.view_fakes import RecordingClient

REPO_ROOT = Path(__file__).resolve().parents[3]

TOOLS = [
    "dfe_hunts_executions_list",
    "dfe_hunts_get",
    "dfe_hunts_list",
    "dfe_my_access",
    "dfe_queries_views",
    "dfe_queries_views_execute",
    "dfe_queries_views_get",
    "dfe_schemas_vocabulary",
    "dfe_sources_columns_list",
    "dfe_sources_list",
    "dfe_sources_sample_rows",
]
SQL_TOOL = "dfe_queries_sql"
VIEW = "dfe_v_analytics_events"
# A view that takes no org, so a caller held to its orgs isn't shown it.
EVERY_ORG_VIEW = "dfe_v_system_sizes"
VIEW_ROWS = [
    (VIEW, "CREATE VIEW v AS SELECT n FROM t WHERE org = {org_id:String}", None),
    (EVERY_ORG_VIEW, "CREATE VIEW v AS SELECT sum(bytes) FROM t", None),
]

# The operations that read through a POST. Any other method but GET fails the walk below.
READING_POSTS = {"/api/v1/queries/sql", "/api/v1/queries/views/{label}/execute"}

type Call = Callable[..., Any]


@pytest.fixture
def sql_on() -> bool:
    """Whether the deployment turned direct SQL on, which a test may parametrize."""
    return False


@pytest.fixture
def mcp_settings() -> MCPSettings:
    """The deployment's MCP settings, which a test may parametrize."""
    return MCPSettings(enabled=True)


@pytest.fixture
def settings(tmp_path, sql_on: bool, mcp_settings: MCPSettings) -> DFESettings:
    (tmp_path / "hunts").mkdir()
    update = {
        "hunts": HuntsSettings(hunt_dir=str(tmp_path / "hunts")),
        "mcp": mcp_settings,
        "query_views": QueryViewSettings(direct_sql=DirectSqlSettings(enabled=sql_on)),
    }
    return make_api_settings(tmp_path).model_copy(update=update)


@pytest.fixture
def ch() -> _Rows:
    return _Rows()


@pytest.fixture
def app(settings: DFESettings, ch: _Rows, monkeypatch) -> Iterator[FastAPI]:
    # The view executor reads the process settings, so give it this app's, with auth on.
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    application = create_app(settings)
    waive_reauth(application)
    application.dependency_overrides[get_clickhouse_client] = lambda: ch
    try:
        yield application
    finally:
        _registries.clear()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as c:
        admin_on_its_own_password(app)
        yield c


@pytest.fixture
def reader(app: FastAPI, client: TestClient) -> RecordingClient:
    """Two views, as ``system.tables`` names them, over a client recording what it is sent."""
    tables = SimpleNamespace(query=lambda _sql, parameters: SimpleNamespace(result_rows=VIEW_ROWS))
    recording = RecordingClient()
    app.state.view_executor = ViewExecutor(
        restricted_client=recording,
        catalog=ViewCatalog(tables, database="dfe"),
        database="dfe",
    )
    return recording


def rpc(client: TestClient, token: str | None, method: str, **params: Any):
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return client.post("/mcp", json=body, headers=headers)


def call(client: TestClient, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
    answer = rpc(client, token, "tools/call", name=tool, arguments=arguments)
    assert answer.status_code == 200, answer.text
    return answer.json()["result"]["structuredContent"]


def admin(app: FastAPI, settings: DFESettings) -> str:
    return session_token(app, settings, {"sub": "admin"})


@pytest.fixture
def key(app: FastAPI, client: TestClient, settings: DFESettings) -> Callable[..., str]:
    """Mint an API key whose one group holds the given roles, at the org's scope if one is named."""
    headers = {"Authorization": f"Bearer {admin(app, settings)}"}

    def mint(name: str, roles: list[str], org: str = "") -> str:
        scope = f"org:{org}" if org else "system"
        app.state.group_store.create(name, roles=roles, scope=scope)
        body = {"name": name, "groups": [name], "org": org}
        made = client.post("/api/v1/auth/api-keys", json=body, headers=headers)
        assert made.status_code == 201, made.text
        return made.json()["full_key"]

    return mint


def test_off_by_default_serves_nothing_and_never_loads_the_sdk(tmp_path):
    assert MCPSettings().enabled is False
    _registries.clear()
    with TestClient(create_app(make_api_settings(tmp_path))) as c:
        assert c.post("/mcp", json={}).status_code == 404
        assert c.get("/.well-known/oauth-protected-resource/mcp").status_code == 404
    _registries.clear()

    script = (
        "import sys\n"
        "from dfe_engine.api.app import create_app\n"
        "from dfe_engine.settings import DFESettings\n"
        "create_app(DFESettings(env='test'))\n"
        "print([m for m in ('mcp', 'scalo.mcp', 'jsonschema') if m in sys.modules])\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "[]"


@pytest.mark.parametrize("token", [None, "dfe_nope.nope", "not-a-token"])
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("tools/list", {}),
        ("tools/call", {"name": "dfe_sources_list", "arguments": {}}),
        ("initialize", {}),
    ],
)
def test_a_caller_the_api_would_refuse_gets_401_and_no_tool_name(client, token, method, params):
    answer = rpc(client, token, method, **params)

    assert answer.status_code == 401
    assert answer.headers["WWW-Authenticate"].startswith("Bearer")
    assert "dfe_sources" not in answer.text


def _change_key(app: FastAPI, **fields: Any) -> None:
    store = app.state.api_key_store
    store._write(store.get("caller").model_copy(update=fields))


@pytest.mark.parametrize(
    ("refuse", "code", "detail"),
    [
        pytest.param(
            lambda app: _change_key(app, expires_at="2020-01-01T00:00:00+00:00"),
            "unauthorized",
            "API key expired",
            id="expired-key",
        ),
        pytest.param(
            lambda app: _change_key(app, enabled=False),
            "unauthorized",
            "API key disabled",
            id="disabled-key",
        ),
        pytest.param(
            lambda app: app.state.org_registry.update("acme", enabled=False),
            "org_disabled",
            "Your organisation is disabled",
            id="disabled-org",
        ),
        pytest.param(
            lambda app: (app.state.org_registry._dir / "acme.yaml").write_text("a: ["),
            "org_unreadable",
            "Your organisation's file does not load, so you can't sign in",
            id="unreadable-org",
        ),
    ],
)
def test_a_known_key_is_told_why_it_is_refused(client, app, key, refuse, code, detail):
    app.state.org_registry.create("acme", org_ids=["t-acme"])
    token = key("caller", ["org_viewer"], "acme")
    refuse(app)

    answer = rpc(client, token, "tools/list")

    assert (answer.status_code, answer.json()["code"]) == (401, code), answer.text
    assert answer.json()["detail"] == detail
    assert answer.headers["WWW-Authenticate"].startswith("Bearer")


def test_an_account_on_an_issued_password_is_told_to_change_it(client, app, settings):
    store = app.state.account_store
    name = admin_account_name(settings.auth.local.admin_name)
    issued = store.get(name).model_copy(update={"password_change_required": True})
    store.put(issued, allow_protected=True)

    answer = rpc(client, admin(app, settings), "tools/list")

    assert (answer.status_code, answer.json()["code"]) == (403, "password_change_required")
    assert "POST /api/v1/auth/accounts/reset-password" in answer.json()["detail"]


def test_a_browser_origin_is_refused(client, app, settings):
    client.headers["Origin"] = "https://other.example.com"

    answer = rpc(client, admin(app, settings), "tools/list")

    assert (answer.status_code, answer.json()["code"]) == (403, "origin_not_allowed")


def test_gateway_identity_headers_sign_nobody_in(client, app):
    app.state.settings.auth.trust_proxy_auth_headers = True
    provider = app.state.settings.auth.proxy_provider
    app.state.group_store.update("dfe-analysts", source_provider=provider, source_id="dfe-analysts")
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer not-a-token",
        "X-Oidc-Subject": "nia@example.com",
        "X-Oidc-Groups": "dfe-analysts",
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
    assert client.post("/mcp", json=body, headers=headers).status_code == 401


@pytest.mark.parametrize("sql_on", [False, True], ids=["sql-off", "sql-on"])
def test_every_listed_tool_only_reads(client, app, settings, sql_on):
    listed = rpc(client, admin(app, settings), "tools/list").json()["result"]["tools"]
    operations = {tool.name: tool for tool in tools_from_spec(app.openapi())}

    assert [tool["name"] for tool in listed] == sorted(TOOLS + [SQL_TOOL] * sql_on)
    for tool in listed:
        operation = operations[tool["name"]]
        assert tool["annotations"]["readOnlyHint"] is True, tool["name"]
        assert tool["annotations"]["destructiveHint"] is False, tool["name"]
        assert "dry_run" not in tool["inputSchema"]["properties"], tool["name"]
        assert operation.method == "GET" or operation.path in READING_POSTS, tool["name"]
        assert tool["description"], tool["name"]


@pytest.mark.parametrize("sql_on", [True])
def test_the_docs_page_lists_every_tool_as_it_is(app):
    spec = app.openapi()
    expected = []
    for tool in tools_from_spec(spec):
        action = spec["paths"][tool.path][tool.method.lower()]["x-scalo"].get("action")
        permission = f"`{action}`" if action else "any caller"
        expected.append(f"| `{tool.name}` | {tool.description.splitlines()[0]} | {permission} |")
    page = (REPO_ROOT / "docs/reference/mcp.md").read_text(encoding="utf-8")

    assert [
        row for row in page.splitlines() if row.startswith("| `dfe_") and "`dfe_v_" not in row
    ] == expected


@pytest.mark.parametrize("sql_on", [True])
@pytest.mark.parametrize(
    ("roles", "code"),
    [(["data_analyst_viewer"], "forbidden"), (["admin"], "group_unprovisioned")],
    ids=["no-permission", "permission"],
)
def test_sql_through_mcp_gets_what_the_same_key_gets_from_the_api(client, key, roles, code):
    token, body = key("caller", roles), {"sql": "SELECT 1"}

    through_mcp = call(client, token, SQL_TOOL, body=body)

    direct = client.post("/api/v1/queries/sql", json=body, headers={"X-API-Key": token})
    assert through_mcp["status"] == direct.status_code
    assert through_mcp["body"]["code"] == direct.json()["code"] == code


def test_sql_is_no_tool_while_it_is_off(client, app, settings):
    answer = rpc(
        client,
        admin(app, settings),
        "tools/call",
        name=SQL_TOOL,
        arguments={"body": {"sql": "SELECT 1"}},
    )

    assert "structuredContent" not in answer.json().get("result", {}), answer.text


def test_an_opted_in_write_stops_the_app_being_built(app):
    @app.post("/api/v1/sources/wipe", openapi_extra=scalo_extra(mcp=McpHints(read_only=False)))
    def wipe(dry_run: bool = True) -> None: ...

    app.openapi_schema = None
    with pytest.raises(McpSpecError, match="read only"):
        refuse_writes(app)


def test_two_replicas_list_the_same_tools(client, app, settings, tmp_path):
    first = rpc(client, admin(app, settings), "tools/list").json()["result"]
    second = create_app(settings)
    with TestClient(second) as other:
        admin_on_its_own_password(second)
        assert rpc(other, admin(second, settings), "tools/list").json()["result"] == first


def test_an_older_client_that_initializes_is_served(client, app, settings):
    answer = rpc(
        client,
        admin(app, settings),
        "initialize",
        protocolVersion="2025-06-18",
        capabilities={},
        clientInfo={"name": "test", "version": "1"},
    )

    assert answer.status_code == 200, answer.text
    assert answer.json()["result"]["protocolVersion"] == "2025-06-18"
    assert answer.json()["result"]["instructions"] == instructions(settings)
    assert "mcp-session-id" not in answer.headers


@pytest.mark.parametrize("sql_on", [False, True], ids=["sql-off", "sql-on"])
def test_instructions_are_short_and_name_only_real_tools(settings, sql_on):
    text = instructions(settings)
    words = text.replace(",", " ").replace(":", " ").replace(".", " ").split()

    assert len(words) < 220
    named = {word for word in words if word.startswith("dfe_")}
    assert named - set(TOOLS) == ({SQL_TOOL} if sql_on else set())


def test_instructions_state_the_limits_a_query_runs_under(settings):
    views = settings.query_views
    views.default_limit, views.max_limit = 700, 9000
    views.default_timeout, views.max_execution_time = 30, 10

    text = instructions(settings)

    assert "at most 700 rows, or options.limit up to 9000, and stops after 10 seconds" in text


def test_a_call_outlasts_a_statement_at_its_limit(app, settings, monkeypatch):
    settings.query_views.max_timeout = 600
    settings.query_views.direct_sql.enabled = True
    waits = []
    monkeypatch.setattr(mcp_server, "mount", lambda *_args, **kw: waits.append(kw["call_timeout"]))

    mcp_server.mount_mcp(app, settings)

    # What DirectSqlSession.run waits for the caller's rights, then for the statement.
    each = settings.clickhouse.interactive_budget_seconds + _GRACE_SECONDS
    assert waits[0] > each + (each + 600)


def _path_arguments() -> list[tuple[str, str]]:
    spec = create_app(DFESettings(env="test")).openapi()
    found = [(tool.name, a.name) for tool in tools_from_spec(spec) for a in tool.path_arguments]
    _registries.clear()
    return found


@pytest.mark.parametrize(
    "value", ["", ".", "..", "a/b", "../auth/me", "a%2Fb", "%2e%2e", "..%2Fauth%2Fme", "a?b#c"]
)
@pytest.mark.parametrize(("tool", "argument"), _path_arguments())
def test_a_path_argument_names_one_segment_of_its_own_route(
    client, app, settings, monkeypatch, tool, argument, value
):
    """Each call is refused before it is sent, or reaches the tool's route with the value as sent."""
    operation = next(t for t in tools_from_spec(app.openapi()) if t.name == tool)
    sent: list[tuple[str | None, str]] = []
    template = mcp_server._route_template

    def record(target: FastAPI, method: str, path: str) -> str | None:
        found = template(target, method, path)
        sent.append((found, path))
        return found

    monkeypatch.setattr(mcp_server, "_route_template", record)
    body = {"body": {}} if operation.method == "POST" else {}

    answer = call(client, admin(app, settings), tool, **{argument: value}, **body)

    if value in {"", ".", ".."} or "/" in value:
        assert "must be one path segment" in answer["error"]
        assert sent == []
    else:
        wire = operation.path_arguments[0].wire
        assert sent == [(operation.path, operation.path.replace(f"{{{wire}}}", value))]


def test_a_path_argument_that_names_another_route_is_not_found(client, app, settings, reader):
    """Every fixed path one segment away from a tool's own, by the same method."""
    tools = tools_from_spec(app.openapi())
    served = {(tool.method, tool.path) for tool in tools}
    checked = set()
    for tool in tools:
        if not tool.path_arguments:
            continue
        [argument] = tool.path_arguments
        head, tail = tool.path.split(f"{{{argument.wire}}}")
        for path, operations in app.openapi()["paths"].items():
            value = path.removeprefix(head).removesuffix(tail)
            fixed = path == f"{head}{value}{tail}" and value and not {"/", "{"} & set(value)
            if not fixed or tool.method.lower() not in operations or (tool.method, path) in served:
                continue
            answer = call(client, admin(app, settings), tool.name, **{argument.name: value})
            assert (answer["status"], answer["body"]["code"]) == (404, "not_found"), path
            assert path in answer["body"]["detail"]
            checked.add(path)

    assert {"/api/v1/hunts/status", "/api/v1/queries/views/namespaces"} <= checked


def test_a_call_keeps_the_client_and_request_id_it_was_made_with(client, app, key, reader):
    app.state.org_registry.create("acme", org_ids=["t-acme"])
    token = key("caller", ["org_viewer"], "acme")
    callers = []
    client.headers.update({"X-Request-ID": "abc", "User-Agent": "claude/1"})
    execute = app.state.view_executor.execute
    app.state.view_executor.execute = lambda **sent: (
        callers.append(sent["auth"]),
        execute(**sent),
    )[1]

    ran = call(client, token, "dfe_queries_views_execute", label=VIEW, body={})

    assert ran["body"]["request_id"] == "abc", ran
    [caller] = callers
    assert caller.user_agent == "claude/1"


READS = {
    "dfe_sources_list": {},
    "dfe_my_access": {},
    "dfe_queries_views": {},
    "dfe_queries_views_get": {"label": VIEW},
    "dfe_queries_views_execute": {"label": VIEW, "body": {}},
    "dfe_sources_sample_rows": {"source_name": NOMETA_SOURCE},
    "dfe_schemas_vocabulary": {},
    "dfe_hunts_list": {},
}


@pytest.mark.parametrize(
    ("roles", "org", "allowed"),
    [
        (
            ["org_viewer"],
            "acme",
            {
                "dfe_sources_list",
                "dfe_my_access",
                "dfe_queries_views",
                "dfe_queries_views_get",
                "dfe_queries_views_execute",
            },
        ),
        (["data_analyst"], "", set(READS) - {"dfe_queries_views_execute"}),
        (["admin"], "", set(READS) - {"dfe_queries_views_execute"}),
    ],
    ids=["org-viewer", "analyst", "admin"],
)
def test_a_key_gets_what_the_same_key_gets_from_the_api(
    client, app, key, reader, roles, org, allowed
):
    app.state.org_registry.create("acme", org_ids=["t-acme"])
    token = key("caller", roles, org)
    assert [t["name"] for t in rpc(client, token, "tools/list").json()["result"]["tools"]] == TOOLS

    operations = {tool.name: tool for tool in tools_from_spec(app.openapi())}
    got = {}
    for name, arguments in READS.items():
        got[name] = call(client, token, name, **arguments)["status"]
        operation = operations[name]
        path = operation.path.format_map({"label": VIEW, "source_name": NOMETA_SOURCE})
        direct = client.request(
            operation.method, path, json=arguments.get("body"), headers={"X-API-Key": token}
        )
        assert got[name] == direct.status_code, name

    assert {name for name, status in got.items() if status == 200} == allowed
    assert {status for status in got.values() if status != 200} <= {403}


def test_an_org_key_reads_its_own_org_alone(client, app, key, reader, ch):
    for org in ("acme", "globex"):
        app.state.org_registry.create(org, org_ids=[f"t-{org}"])
    define_role(app, "org_reader", ["query:execute", "source:read", "schema:read"], scoped=True)
    app.state.org_registry.home.set(actor="test", name="acme")
    token = key("acme-reader", ["org_reader"], "acme")

    sent = {"label": VIEW, "body": {"params": {"org_id": "globex"}}}
    ran = call(client, token, "dfe_queries_views_execute", **sent)
    rows = call(client, token, "dfe_sources_sample_rows", source_name=NOMETA_SOURCE)

    assert ran["status"] == 200, ran
    assert reader.parameters == {"org_id": "t-acme"}
    assert rows["status"] == 200, rows
    [(_sql, bound)] = ch.row_reads()
    assert bound["orgs"] == ["t-acme"]
    assert call(client, token, "dfe_my_access")["body"]["org_id"] == "acme"

    app.state.org_registry.create("two", org_ids=["t-1", "t-2"])
    ran = call(
        client, key("two-reader", ["org_viewer"], "two"), "dfe_queries_views_execute", **sent
    )
    assert (ran["status"], ran["body"]["code"]) == (409, "several_tenant_ids"), ran
    assert "an administrator sets the org's tenant ids" in ran["body"]["detail"]


@pytest.mark.parametrize(
    ("roles", "org", "seen"),
    [
        pytest.param(["org_viewer"], "acme", [VIEW], id="org-viewer"),
        pytest.param(["data_analyst"], "", [VIEW, EVERY_ORG_VIEW], id="analyst"),
    ],
)
def test_a_caller_is_shown_the_views_its_orgs_allow(client, app, key, reader, roles, org, seen):
    app.state.org_registry.create("acme", org_ids=["t-acme"])
    token = key("caller", roles, org)
    namespaces = client.get("/api/v1/queries/views/namespaces", headers={"X-API-Key": token})
    other = call(client, token, "dfe_queries_views_get", label=EVERY_ORG_VIEW)

    listed = call(client, token, "dfe_queries_views")["body"]["items"]
    assert [view["name"] for view in listed] == seen
    assert namespaces.json()["items"] == [name.split("_")[2] for name in seen]
    assert other["status"] == (200 if EVERY_ORG_VIEW in seen else 404)


def test_the_views_list_leaves_the_sql_out_unless_asked(client, app, settings, reader):
    token = admin(app, settings)

    basic = call(client, token, "dfe_queries_views")["body"]["items"]
    full = call(client, token, "dfe_queries_views", response_format="full")["body"]["items"]

    assert [view["create_sql"] for view in basic] == ["", ""]
    assert [view["create_sql"] for view in full] == [sql for _, sql, _ in VIEW_ROWS]
    assert basic[0]["parameters"] == full[0]["parameters"] != []


def test_a_key_in_authorization_signs_in_to_mcp_alone(client, key):
    token = key("machine", ["admin"])

    assert call(client, token, "dfe_my_access")["status"] == 200
    direct = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert direct.status_code == 401


def test_a_refusal_says_what_to_change(client, app, settings):
    token = admin(app, settings)

    missing = call(client, token, "dfe_sources_columns_list", name="nope")
    unknown = call(client, token, "dfe_sources_list", colour="red")

    assert (missing["status"], missing["body"]["code"]) == (404, "not_found")
    assert "nope" in missing["body"]["detail"]
    assert "colour" in unknown["error"]


@pytest.mark.parametrize("mcp_settings", [MCPSettings(enabled=True, max_answer_bytes=1024)])
def test_an_answer_too_large_for_an_ai_client_says_to_ask_for_less(client, app, settings):
    token = admin(app, settings)

    said = call(client, token, "dfe_sources_list")
    missing = call(client, token, "dfe_sources_columns_list", name="nope")
    headers = {"Authorization": f"Bearer {token}"}
    direct = client.get("/api/v1/sources", headers=headers)

    assert (said["status"], said["body"]["code"]) == (422, "answer_too_large"), said
    assert "page_size" in said["body"]["detail"]
    assert missing["status"] == 404
    assert direct.status_code == 200
    assert len(direct.content) > 1024


def test_the_basic_source_list_leaves_the_tree_out(client, app, settings):
    token = admin(app, settings)

    basic = call(client, token, "dfe_sources_list", response_format="basic", page_size=1)["body"]
    full = call(client, token, "dfe_sources_list", page_size=1)["body"]

    assert basic["items"] == full["items"]
    assert basic["next_page_token"]
    assert basic["objects"]["items"] == []
    assert full["objects"]["items"]
