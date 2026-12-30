#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_rule_executions.py
#  Purpose:      The paginated list of finished fires for hunts that name one rule
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A rule's executions are the fires of the hunts that name it. A queued run-now
is not one, a rule no hunt names has an empty list, and the rows a fire wrote
are counted, not returned.
"""

import pytest
from scalo.resilience import ServiceUnavailable

from dfe_engine.hunts.rule_creation_service import CostEstimate
from tests.support.held_callers import caller_in_group, define_role

pytestmark = pytest.mark.usefixtures("customer_orgs")

_RULE = {
    "name": "certutil",
    "display_name": "Certutil Abuse",
    "severity": "high",
    "source": "main",
    "where_clause": "severity = 'high'",
    "estimate_cost": False,
}

_HUNT = {
    "name": "visible_hunt",
    "display_name": "Visible Hunt",
    "cron": "*/5 * * * *",
    "global_target_table_name": "dfe.detection",
    "global_source_table_name": "dfe.main",
    "customers": ["org_a"],
    "rules": ["certutil"],
}

_ESTIMATE = CostEstimate(
    estimated_rows=4,
    rows_in_window=10,
    projected_per_day=96,
    match_ratio=0.4,
    band="ok",
    window_minutes=60,
    duration_ms=3.0,
).model_dump_json()


class _Result:
    def __init__(self, rows: list) -> None:
        self.result_rows = rows


class _Executions:
    def __init__(self, *, fail: BaseException | None = None) -> None:
        self.fail = fail
        self.sql: list[str] = []
        self.parameters: list[dict] = []

    def query(self, sql: str, parameters: dict | None = None) -> _Result:
        self.sql.append(sql)
        self.parameters.append(parameters or {})
        if self.fail is not None:
            raise self.fail
        if sql.startswith("SELECT count()"):
            return _Result([[2]])
        no_alert = ("", 0, "", [], 0)
        return _Result(
            [
                ("visible_hunt", 1_700_000_100, "completed", 4, "", 12.5, 60, _ESTIMATE, *no_alert),
                (
                    "visible_hunt",
                    1_700_000_000,
                    "failed",
                    0,
                    "Code: 241. memory limit",
                    1500.0,
                    60,
                    "",
                    *no_alert,
                ),
            ]
        )


@pytest.fixture
def stored_rule(client, admin_headers):
    response = client.post("/api/v1/rules", json=_RULE, headers=admin_headers)
    assert response.status_code == 201, response.text
    try:
        yield _RULE["name"]
    finally:
        client.delete(f"/api/v1/rules/{_RULE['name']}", headers=admin_headers)


@pytest.fixture
def created_hunt(client, admin_headers, stored_rule):
    response = client.post("/api/v1/hunts", json=_HUNT, headers=admin_headers)
    assert response.status_code == 201, response.text
    try:
        yield _HUNT["name"]
    finally:
        client.delete(f"/api/v1/hunts/{_HUNT['name']}", headers=admin_headers)


def test_a_missing_rule_has_no_executions(client, admin_headers):
    response = client.get("/api/v1/rules-v2/no-such-rule/executions", headers=admin_headers)
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_a_rule_no_hunt_names_has_an_empty_list(client, admin_headers, stored_rule, monkeypatch):
    from dfe_engine.api.v1 import rulesV2

    def _boom(_settings):
        raise AssertionError("clickhouse was queried")

    monkeypatch.setattr(rulesV2, "_data_database_client", _boom)

    response = client.get(f"/api/v1/rules-v2/{stored_rule}/executions", headers=admin_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["total_size"] == 0
    assert body["next_page_token"] is None


def test_executions_list_the_fires_of_hunts_that_name_the_rule(
    client, admin_headers, stored_rule, created_hunt, monkeypatch
):
    from dfe_engine.api.v1 import rulesV2

    clickhouse = _Executions()
    monkeypatch.setattr(rulesV2, "_data_database_client", lambda _settings: (clickhouse, "dfe"))

    response = client.get(f"/api/v1/rules-v2/{stored_rule}/executions", headers=admin_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["total_size"] == 2
    assert body["next_page_token"] is None
    finished, failed = body["items"]
    assert finished["execution_id"] == f"{created_hunt}:1700000100"
    assert finished["hunt_name"] == created_hunt
    assert finished["fire"] == 1_700_000_100
    assert finished["status"] == "completed"
    assert finished["rows_returned"] == 4
    assert finished["error"] is None
    assert finished["execution_time_ms"] == 12.5
    assert finished["cost_window_minutes"] == 60
    assert finished["cost_estimate"]["estimated_rows"] == 4
    assert finished["cost_estimate"]["window_minutes"] == 60
    assert "results" not in finished
    assert failed["execution_id"] == f"{created_hunt}:1700000000"
    assert failed["status"] == "failed"
    assert failed["rows_returned"] == 0
    assert failed["error"] == "Code: 241. memory limit"
    assert failed["execution_time_ms"] == 1500.0
    assert failed["cost_estimate"]["warnings"] == [
        "The alert volume was not measured for this execution."
    ]
    assert all(parameters["hunts"] == [created_hunt] for parameters in clickhouse.parameters)
    assert all(created_hunt not in sql for sql in clickhouse.sql)
    assert all("hunt_run" in sql and "ALTER" not in sql for sql in clickhouse.sql)


def test_executions_span_every_hunt_that_names_the_rule(
    client, admin_headers, stored_rule, created_hunt, monkeypatch
):
    from dfe_engine.api.v1 import rulesV2

    other = {**_HUNT, "name": "another_hunt", "display_name": "Another Hunt"}
    assert client.post("/api/v1/hunts", json=other, headers=admin_headers).status_code == 201
    clickhouse = _Executions()
    monkeypatch.setattr(rulesV2, "_data_database_client", lambda _settings: (clickhouse, "dfe"))
    try:
        response = client.get(f"/api/v1/rules-v2/{stored_rule}/executions", headers=admin_headers)
    finally:
        client.delete("/api/v1/hunts/another_hunt", headers=admin_headers)

    assert response.status_code == 200
    assert clickhouse.parameters[0]["hunts"] == ["another_hunt", created_hunt]


def test_an_unreachable_coordination_table_is_a_503(
    client, admin_headers, stored_rule, created_hunt, monkeypatch
):
    from dfe_engine.api.v1 import rulesV2

    down = _Executions(fail=ServiceUnavailable("down"))
    monkeypatch.setattr(rulesV2, "_data_database_client", lambda _settings: (down, "dfe"))

    response = client.get(f"/api/v1/rules-v2/{stored_rule}/executions", headers=admin_headers)

    assert response.status_code == 503


def test_a_query_failure_is_not_reported_as_clickhouse_down(
    client, admin_headers, stored_rule, created_hunt, monkeypatch
):
    from dfe_engine.api.v1 import rulesV2

    monkeypatch.setattr(
        rulesV2,
        "_data_database_client",
        lambda _settings: (_Executions(fail=RuntimeError("bad sql")), "dfe"),
    )

    response = client.get(f"/api/v1/rules-v2/{stored_rule}/executions", headers=admin_headers)

    assert response.status_code == 500
    assert response.json()["code"] == "executions_unavailable"


@pytest.mark.parametrize(
    ("permissions", "status"),
    [
        pytest.param(None, 401, id="no-credentials"),
        pytest.param(["hunt:read"], 403, id="no-rule-read"),
        pytest.param(["rule:read"], 200, id="rule-read"),
    ],
)
def test_executions_need_rule_read(
    client, app, api_settings, created_hunt, monkeypatch, permissions, status
):
    from dfe_engine.api.v1 import rulesV2

    monkeypatch.setattr(rulesV2, "_data_database_client", lambda _settings: (_Executions(), "dfe"))
    url = "/api/v1/rules-v2/certutil/executions"
    if permissions is None:
        response = client.get(url)
    else:
        define_role(app, "rule_executions_probe", permissions, scoped=False)
        caller = caller_in_group(
            app, api_settings, "probe", roles=["rule_executions_probe"], org_ids=[]
        )
        response = caller.get(url)

    assert response.status_code == status, response.text


@pytest.mark.parametrize("scoped", [True, False], ids=["held-to-an-org", "every-org"])
def test_a_caller_sees_through_a_rule_only_the_fires_its_hunt_shows_them(
    app, client, api_settings, created_hunt, stored_rule, monkeypatch, scoped
):
    from dfe_engine.api.v1 import hunts, rulesV2

    for module in (hunts, rulesV2):
        monkeypatch.setattr(module, "_data_database_client", lambda _s: (_Executions(), "dfe"))
    monkeypatch.setattr(hunts, "read_hunt_executions", lambda *_args, **_kwargs: ([], 0))
    define_role(app, "reads", ["hunt:read", "rule:read"], scoped=scoped)
    caller = caller_in_group(app, api_settings, "reads", roles=["reads"], org_ids=["org_a"])

    of_hunt = caller.get(f"/api/v1/hunts/{created_hunt}/executions")
    of_rule = caller.get(f"/api/v1/rules-v2/{stored_rule}/executions")

    assert of_hunt.status_code == (403 if scoped else 200)
    assert of_rule.status_code == 200
    assert of_rule.json()["total_size"] == (0 if scoped else 2)
    assert len(of_rule.json()["items"]) == (0 if scoped else 2)
