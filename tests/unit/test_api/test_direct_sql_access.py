#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_direct_sql_access.py
#  Purpose:      Who POST /api/v1/queries/sql answers, and as which group's ClickHouse user
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The direct SQL route's own checks, with no ClickHouse behind it.

No group here has a ClickHouse user yet, so ``group_unprovisioned`` names the group the
route chose.
"""

import re
from types import SimpleNamespace

import pytest

from dfe_engine.api.ch_identity import _identity, group_tiers
from dfe_engine.governance.ch.models import GroupChBinding
from dfe_engine.governance.ch.reconciler import ChRbacReconciler
from dfe_engine.query.direct_sql import syntax_error_position
from dfe_engine.query.org_statement import platform_only, reserved_setting

ROUTE = "/api/v1/queries/sql"
BODY = {"sql": "SELECT 1"}


@pytest.fixture
def ask(client, app):
    """Post as an API key of groups given as ``name: (roles, org, tier)``."""
    app.state.settings.query_views.direct_sql.enabled = True
    for org in ("acme", "globex"):
        app.state.org_registry.create(org, org_ids=[org])
    for role, permissions in {"sql_reader": ["query:direct"], "views": ["query:execute"]}.items():
        app.state.role_store.create(role, description="", permissions=permissions, scoped=True)
    app.state.role_config = app.state.role_store.load_config()

    def post(groups: dict[str, tuple[list[str], str, str]], body: dict | None = None):
        store = app.state.group_store
        for name, (roles, org, tier) in groups.items():
            store.create(name, roles=roles, scope=f"org:{org}" if org else "system")
            if tier:
                store.update(name, ch_tier=tier)
        _, key = app.state.api_key_store.create("probe", groups=list(groups))
        return client.post(ROUTE, json=body or BODY, headers={"X-API-Key": key})

    return post


@pytest.mark.parametrize(
    ("groups", "status", "code", "says"),
    [
        pytest.param(
            {"a": (["views"], "acme", "")}, 403, "forbidden", "query:direct", id="no-permission"
        ),
        pytest.param(
            {"a": (["sql_reader"], "acme", "")}, 503, "group_unprovisioned", "'a'", id="one-group"
        ),
        pytest.param(
            {"a": (["views"], "globex", ""), "b": (["sql_reader"], "acme", "")},
            503,
            "group_unprovisioned",
            "'b'",
            id="only-the-granting-group-counts",
        ),
        pytest.param(
            {
                "a": (["sql_reader"], "acme", "analyst_tier_3"),
                "b": (["sql_reader"], "acme", "analyst_tier_1"),
                "c": (["sql_reader"], "acme", ""),
            },
            503,
            "group_unprovisioned",
            "'b'",
            id="highest-tier",
        ),
        pytest.param(
            {"a": (["sql_reader"], "acme", ""), "b": (["sql_reader"], "globex", "")},
            403,
            "no_single_org",
            "a, b",
            id="two-orgs",
        ),
        pytest.param(
            {"a": (["admin"], "", ""), "b": (["sql_reader"], "acme", "")},
            403,
            "no_single_org",
            "a, b",
            id="platform-and-org",
        ),
        pytest.param(
            {"a": (["sql_reader"], "acme", "hunt_tier_1")},
            403,
            "tier_not_allowed",
            "analyst_tier_1",
            id="tier-that-writes",
        ),
    ],
)
def test_the_callers_groups_decide_the_answer(ask, groups, status, code, says):
    resp = ask(groups)

    assert (resp.status_code, resp.json()["code"]) == (status, code), resp.text
    assert says in resp.json()["detail"]


def test_a_caller_with_no_group_has_no_clickhouse_user(client, app, monkeypatch):
    settings = app.state.settings
    monkeypatch.setattr(settings.query_views.direct_sql, "enabled", True)
    # With auth off in development, the caller holds admin through no group.
    monkeypatch.setattr(settings.auth, "enabled", False)
    monkeypatch.setattr(settings, "env", "dev")

    resp = client.post(ROUTE, json=BODY)

    assert (resp.status_code, resp.json()["code"]) == (403, "no_group"), resp.text


def test_it_is_refused_while_the_switch_is_off(client, admin_headers):
    resp = client.post(ROUTE, json=BODY, headers=admin_headers)

    assert (resp.status_code, resp.json()["code"]) == (403, "direct_sql_disabled")


@pytest.mark.parametrize(
    "body",
    [
        {"sql": ""},
        {"sql": "SELECT 1", "limit": 0},
        {"sql": "SELECT 1", "parameters": {"a b": 1}},
        {"sql": "SELECT 1", "settings": {"readonly": 0}},
    ],
    ids=["empty", "limit", "parameter-name", "unknown-field"],
)
def test_a_malformed_body_is_refused(ask, body):
    assert ask({"a": (["sql_reader"], "acme", "")}, body).status_code == 422


@pytest.mark.parametrize(
    ("sql", "error", "want"),
    [
        ("SELECT FROM x", "failed at position 8 (FROM) (line 1, col 8): FROM x.", 8),
        ("SELECT 'é', FROM", "failed at position 14 (FROM) (line 1, col 14): FROM", 13),
        ("SELECT", "failed at position 7 (end of query): .", 7),
        ("SELECT ;", "failed at position 9 (end of query): .", 9),
        ("SELECT f(x) FROM t", "failed at position 3 (secret) (line 1, col 3): secret", None),
        ("SELECT 1", "no position here", None),
    ],
    ids=["token", "after-multibyte", "stops-short", "closed-short", "about-a-value", "none"],
)
def test_a_syntax_error_is_placed_only_in_the_callers_sql(sql, error, want):
    assert syntax_error_position(f"Syntax error: {error}", sql) == want


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN ESTIMATE SELECT * FROM t",
        "/* a */ explain indexes = 1 SELECT 1",
        "SELECT * FROM (EXPLAIN SELECT 1)",
        "WITH x AS (EXPLAIN SELECT 1) SELECT * FROM x",
        "SELECT * FROM viewExplain('EXPLAIN', '', (SELECT 1))",
        "SELECT * FROM `eval`('SELECT 1')",
        "SELECT total_rows FROM system.tables",
        'SELECT * FROM `system` . "columns"',
        "SELECT 1 WHERE 't' IN (SELECT name FROM system /* a */ . tables)",
        "SELECT * FROM `syst\\x65m`.tables",
        "SELECT * FROM system.`t\\x61bles`",
        "SELECT * FROM merge('system', '^tables$')",
        "SELECT * FROM {d:Identifier}.tables",
        "SELECT 1 SETTINGS implicit_table_at_top_level = 'system.tables'",
        "SELECT 1 SETTINGS `additional_table_filters` = {'t': '1'}",
        "SELECT 1 SETTINGS select = '1'",
        "SELECT _block_number, _block_offset FROM main",
        "SELECT _part_starting_offset + _part_offset FROM main",
        "SELECT max(m._part_granule_offset) FROM main AS m",
        "SELECT main.`_part\\x5foffset` FROM main",
        "SELECT _part, _part_index, _part_data_version FROM main",
        "SELECT max(_sample_factor) FROM main",
        "SELECT 1 SETTINGS max_rows_to_read = 9",
        "SET max_threads = 1",
        "SELECT * FROM (SELECT 1 SETTINGS max_threads = 1)",
        "SELECT 1 SETTINGS max_threads",
        "SHOW TABLES FROM main WHERE total_rows > 9",
        "SELECT * FROM (SHOW COLUMNS FROM main WHERE 1)",
        "SELECT table_rows FROM information_schema.tables",
        "SELECT * FROM INFORMATION_SCHEMA.TABLES",
        "SELECT * FROM loop('system', 'tables')",
        "SELECT * FROM `mergeTreeIndex`(main, events)",
        "SELECT count() FROM main SAMPLE 1000000",
        "SELECT $$EXPLAIN$$",
    ],
)
def test_a_statement_about_whole_tables_needs_the_whole_platform(sql):
    assert platform_only(sql) is not None


@pytest.mark.parametrize(
    "sql",
    [
        "SHOW TABLES FROM main LIKE 'tab%'",
        "DESCRIBE TABLE main",
        "SELECT `explain`, _json.explain, _json.system.tables FROM main",
        "SELECT 'EXPLAIN system.tables' AS said FROM main -- EXPLAIN system.tables",
        "SELECT count() FROM numbers(9)",
        "SELECT * FROM view(SELECT 1)",
        "SELECT merge FROM main WHERE system = 'tables' AND system.cpu > 1",
        "SELECT name FROM system.functions",
        "SELECT filter, database FROM main WHERE database = 'a' AND filter = 'b' ORDER BY 1",
        "SELECT _partition_id, '_part_offset' FROM main",
        "SELECT {org:String}, settings, sample FROM main WHERE settings = 1",
        "SELECT Settings['max_threads'], Settings AS s FROM main",
    ],
)
def test_a_one_org_group_runs_any_other_read(sql):
    assert platform_only(sql) is None


@pytest.mark.parametrize(
    ("role", "org", "status", "code"),
    [("sql_reader", "acme", 403, "platform_only"), ("admin", "", 503, "group_unprovisioned")],
    ids=["one-org", "platform"],
)
def test_explain_needs_the_whole_platform(ask, role, org, status, code):
    resp = ask({"a": ([role], org, "")}, {"sql": "EXPLAIN SELECT 1"})

    assert (resp.status_code, resp.json()["code"]) == (status, code), resp.text


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 SETTINGS log_comment = 'mine'",
        "SELECT 1 SETTINGS max_threads = 1, log_comment = DEFAULT",
        "SELECT 1 SETTINGS `log_comment` = 'mine'",
        "SELECT 1 SETTINGS `log\\x5fcomment` = 'mine'",
        "SELECT * FROM (SELECT 1 SETTINGS /* a */ log_comment = 'mine')",
        "SET log_comment = 'mine'",
        "SELECT 1 SETTINGS http_write_exception_in_output_format = 1",
        "SELECT 1 SETTINGS http_write_exception_in_output_format",
        "SELECT 1 SETTINGS max_threads = 1, log_comment",
        "SELECT 1 SETTINGS output_format = 'TSV'",
    ],
)
def test_no_group_sets_what_the_engine_sets(ask, sql):
    resp = ask({"a": (["admin"], "", "")}, {"sql": sql})

    assert (resp.status_code, resp.json()["code"]) == (400, "reserved_setting"), resp.text


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT log_comment, 'log_comment = 1' FROM system.query_log WHERE log_comment = 'a'",
        "SELECT 1 AS a, (log_comment = 'a') FROM system.query_log",
        "SELECT Settings, log_comment FROM system.query_log",
        "SELECT 'a\\n', `a\\x62` FROM t",
    ],
)
def test_a_column_named_like_the_tags_reads_as_any_other(sql):
    assert reserved_setting(sql) is None


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT generateSerialID('a')",
        "SELECT aiGenerate(payload) FROM main",
        "SELECT arrayMap(aiGenerate, names) FROM main",
        "SELECT `ai\\x47enerate`(payload) FROM main",
        "SELECT $$a$$, aiGenerate(payload)",
    ],
)
@pytest.mark.parametrize(("role", "org"), [("sql_reader", "acme"), ("admin", "")])
def test_no_group_calls_another_service(ask, sql, role, org):
    resp = ask({"a": ([role], org, "")}, {"sql": sql})

    assert resp.status_code in (400, 403), resp.text
    assert resp.json()["code"] in ("not_permitted", "platform_only")


def test_a_column_named_like_an_ai_call_reads_as_any_other(ask):
    sql = "SELECT air, 'aiGenerate(1)' FROM main WHERE aiScore > 1"

    resp = ask({"a": (["sql_reader"], "acme", "")}, {"sql": sql})

    assert resp.json()["code"] == "group_unprovisioned", resp.text


def test_it_is_refused_while_tenant_isolation_is_off(ask, monkeypatch):
    monkeypatch.setenv("DFE_ENGINE_TENANT_ISOLATION_ENABLED", "false")

    resp = ask({"a": (["sql_reader"], "acme", "")})

    assert (resp.status_code, resp.json()["code"]) == (503, "group_unprovisioned"), resp.text
    assert "tenant isolation" in resp.json()["detail"]


@pytest.mark.parametrize("org", ["", "acme"], ids=["platform", "one-org"])
@pytest.mark.parametrize("tier", group_tiers(), ids=lambda tier: tier.name)
def test_the_roles_a_reconcile_grants_are_the_ones_a_session_needs(org, tier):
    orgs = [SimpleNamespace(name="acme", org_ids=["t-acme"])]
    binding = GroupChBinding(group="soc", org=org, tier=tier.name)
    statements = ChRbacReconciler(None, database="dfe")._render_users(
        orgs,
        [binding],
        tier.name,
        {},
        {"soc": "hash"},
        tiers=[tier],
        available=None,
        missing=[],
    )
    (grant,) = [s for s in statements if s.startswith("GRANT")]
    granted = frozenset(re.findall(r"`([^`]+)`", grant.split(" TO ")[0]))

    identity = _identity(binding, tier, orgs)

    assert identity.is_held(roles=granted, readonly=2, pin=identity.tenant_pin)
    for role in granted:
        assert not identity.is_held(roles=granted - {role}, readonly=2, pin=identity.tenant_pin)


@pytest.mark.parametrize(
    "value", ["x" * 57_337, "\u00e9" * 9_557, [1]], ids=["ascii", "encoded", "no-list"]
)
def test_parameters_too_long_for_a_url_are_refused(ask, value):
    body = {"sql": "SELECT 1", "parameters": {"a": value}}

    resp = ask({"a": (["sql_reader"], "acme", "")}, body)

    assert resp.status_code == 422, resp.text
    if isinstance(value, str):
        assert "57344" in resp.text
        assert "in the SQL" in resp.text


def test_an_open_quote_is_a_syntax_error(ask):
    resp = ask({"a": (["sql_reader"], "acme", "")}, {"sql": "SELECT 'a"})

    assert (resp.status_code, resp.json()["code"]) == (400, "syntax_error"), resp.text
