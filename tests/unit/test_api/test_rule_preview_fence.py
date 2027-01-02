#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_rule_preview_fence.py
#  Purpose:      The alert-volume preview counts only the orgs a rule's hunts and author read
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A rule write's volume preview is held to the orgs its run would read and its author may.

A rule a hunt runs is counted over that hunt's customers, as its compiled statement
reads them. Any rule is held to the orgs its author may read too, so a count never
reports rows from an org the author cannot see.
"""

from types import SimpleNamespace

import pytest
from common.hunt_files import plant_hunt

from dfe_engine.api.deps import get_hunt_config_registry
from dfe_engine.governance.ch.models import hunt_rule_role
from dfe_engine.hunts.rule_creation_service import RuleCreationService
from tests.support.held_callers import caller_in_group, define_role

ORGS = "/api/v1/orgs"
HUNTS = "/api/v1/hunts"
RULES = "/api/v1/rules"
_HUNT = {
    "cron": "*/5 * * * *",
    "rules": ["certutil"],
    "global_source_table_name": "dfe.main",
    "global_target_table_name": "dfe.detection",
}


class _RecordingClickHouse:
    """Parses every rule, and counts 100 events in the window with 2 matches."""

    def __init__(self) -> None:
        self.previews: list[str] = []

    def command(self, *_args, **_kwargs) -> None:
        """Answer the parse check."""

    def query(self, sql: str, **_kwargs) -> SimpleNamespace:
        """Record the preview and answer its two counts."""
        self.previews.append(sql)
        return SimpleNamespace(result_rows=[(100, 2)])


@pytest.fixture
def clickhouse(monkeypatch) -> _RecordingClickHouse:
    recording = _RecordingClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda _self: recording)
    monkeypatch.setattr(RuleCreationService, "_rule_client", lambda _self: recording)
    return recording


@pytest.fixture
def acme_hunt(client, admin_headers) -> None:
    """``windows_hunt`` runs ``certutil`` over acme, whose rows carry ``acme-1``."""
    org = client.post(ORGS, json={"name": "acme", "org_ids": ["acme-1"]}, headers=admin_headers)
    assert org.status_code == 201, org.text
    plant_hunt(
        get_hunt_config_registry(),
        "windows_hunt",
        ["certutil"],
        source="dfe.main",
        customers={"acme": ["acme-1"]},
    )


def _rule(name: str, **extra) -> dict:
    return {"name": name, "source": "main", "where_clause": "severity = 'high'", **extra}


_ACME = "_org_id IN ('acme-1')"


class TestThePreviewCountsWhatTheRunReads:
    def test_a_rule_a_hunt_runs_counts_that_hunts_customers(
        self, client, admin_headers, clickhouse, acme_hunt
    ):
        resp = client.post(RULES, json=_rule("certutil"), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        (sql,) = clickhouse.previews
        assert sql.count(_ACME) == 2

    def test_a_rule_naming_its_hunt_counts_that_hunts_customers(
        self, client, admin_headers, clickhouse, acme_hunt
    ):
        resp = client.post(
            RULES, json=_rule("other", hunt_name="windows_hunt"), headers=admin_headers
        )

        assert resp.status_code == 201, resp.text
        (sql,) = clickhouse.previews
        assert sql.count(_ACME) == 2

    def test_an_update_and_a_hyperdx_view_are_fenced_too(
        self, client, admin_headers, clickhouse, acme_hunt
    ):
        assert client.post(RULES, json=_rule("certutil"), headers=admin_headers).is_success
        update = client.put(f"{RULES}/certutil", json=_rule("certutil"), headers=admin_headers)
        view = client.post(
            f"{RULES}/from-hyperdx",
            json={
                "raw_sql": "SELECT * FROM dfe.main WHERE severity = 'high'",
                "hunt_name": "windows_hunt",
            },
            headers=admin_headers,
        )

        assert update.status_code == 200, update.text
        assert view.status_code == 201, view.text
        assert [sql.count(_ACME) for sql in clickhouse.previews] == [2, 2, 2]

    def test_a_rule_no_hunt_runs_counts_what_its_author_reads(
        self, client, admin_headers, clickhouse, acme_hunt
    ):
        """The admin reads every org, so the count is unfenced."""
        resp = client.post(RULES, json=_rule("lonely"), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        (sql,) = clickhouse.previews
        assert "_org_id" not in sql


class TestAHeldAuthorCountsOnlyItsOwnOrgs:
    @pytest.fixture
    def held(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "dfe_engine.api.v1.rule_creates.held_tenant_ids", lambda *_args: ["t-held"]
        )

    def test_a_rule_no_hunt_runs_counts_the_authors_orgs(
        self, client, admin_headers, clickhouse, acme_hunt, held
    ):
        resp = client.post(RULES, json=_rule("lonely"), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        (sql,) = clickhouse.previews
        assert sql.count("_org_id IN ('t-held')") == 2

    def test_a_hunt_over_none_of_the_authors_orgs_is_left_unmeasured(
        self, client, admin_headers, clickhouse, acme_hunt, held
    ):
        resp = client.post(RULES, json=_rule("certutil"), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        assert clickhouse.previews == []
        assert resp.json()["cost_estimate"]["band"] == "unmeasured"
        assert any("no org" in w for w in resp.json()["rule"]["warnings"])


class _PlanningClickHouse:
    """Answers every statement, and keeps the settings each plan and read went out with."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def command(self, sql: str, settings: dict | None = None) -> None:
        """Record a plan. The parse check reads no table, so it is left out."""
        if sql.startswith("EXPLAIN PLAN"):
            self.sent.append((sql, settings or {}))

    def query(self, sql: str, settings: dict | None = None, **_kwargs) -> SimpleNamespace:
        """Record a read and answer no rows."""
        self.sent.append((sql, settings or {}))
        return SimpleNamespace(result_rows=[])


_SQL = "SELECT * FROM dfe.main WHERE _json.host = 'a'"
_WRITES = {
    "a rule": ("post", RULES, {"name": "r1", "user_sql": _SQL}),
    "a rule on a source": ("post", RULES, _rule("r1", where_clause="_json.host = 'a'")),
    "a stored rule read": ("get", f"{RULES}/certutil", None),
    "a check": ("post", f"{RULES}/validate", {"sql": _SQL}),
    "a check of a search": ("post", f"{RULES}/from-hyperdx/validate", {"raw_sql": _SQL}),
    "a detection": ("post", "/api/v1/rules-v2", {"name": "r1", "user_sql": _SQL}),
    "a detection replaced": ("put", "/api/v1/rules-v2/certutil", {"user_sql": _SQL}),
    "a detection checked": ("post", "/api/v1/rules-v2/validate", {"sql": _SQL}),
    "a hunt": ("post", HUNTS, {**_HUNT, "name": "h1", "customers": ["acme"]}),
    "a hunt replaced": ("put", f"{HUNTS}/windows_hunt", {**_HUNT, "customers": ["acme"]}),
}


class TestAHeldCallersRuleRunsAsTheHuntDoes:
    """Every statement ClickHouse sees with the caller's condition in it goes out under the rule role."""

    @pytest.fixture
    def clients(self, app, client, admin_headers, clickhouse, acme_hunt, monkeypatch):
        assert client.post(RULES, json=_rule("certutil"), headers=admin_headers).is_success
        engine, runner = _PlanningClickHouse(), _PlanningClickHouse()
        monkeypatch.setattr(RuleCreationService, "_query_client", lambda _self: engine)
        monkeypatch.setattr(RuleCreationService, "_rule_client", lambda _self: runner)
        monkeypatch.setattr(RuleCreationService, "target_error", lambda *_args: None)
        return engine, runner

    @pytest.fixture
    def held(self, app, api_settings, clients):
        define_role(app, "author", ["hunt:*", "rule:*"], scoped=True)
        return caller_in_group(app, api_settings, "author1", roles=["author"], org_ids=["acme"])

    @pytest.mark.parametrize(("method", "path", "body"), _WRITES.values(), ids=list(_WRITES))
    def test_a_held_caller(self, held, clients, method, path, body):
        engine, runner = clients

        resp = held.request(method, path, json=body)

        assert resp.is_success, resp.text
        assert engine.sent == []
        assert [sql for sql, _settings in runner.sent if "PLAN SELECT _org_id" in sql]
        assert {settings.get("role") for _sql, settings in runner.sent} == {hunt_rule_role()}

    def test_a_reader_across_orgs_is_planned_as_the_engine(self, client, admin_headers, clients):
        engine, runner = clients

        resp = client.post(f"{RULES}/validate", json={"sql": _SQL}, headers=admin_headers)

        assert resp.json()["valid"] is True, resp.text
        assert [sql for sql, _settings in engine.sent if "PLAN SELECT _org_id" in sql]
        assert runner.sent == []


_CHECKS = {
    "a preview": (
        f"{RULES}/preview",
        {"source": "main", "condition": {"field": "a", "value": "b"}},
    ),
    "a v2 preview": (
        "/api/v1/rules-v2/preview",
        {"source": "main", "condition": {"field": "a", "value": "b"}},
    ),
    "a search": (f"{RULES}/from-hyperdx/validate", {"raw_sql": _SQL}),
}


@pytest.mark.parametrize(("path", "body"), _CHECKS.values(), ids=list(_CHECKS))
def test_a_caller_who_may_only_validate_has_its_check_planned(
    app, api_settings, clickhouse, acme_hunt, monkeypatch, path, body
):
    define_role(app, "checker", ["rule:validate"], scoped=True)
    held = caller_in_group(app, api_settings, "checker1", roles=["checker"], org_ids=["acme"])
    runner = _PlanningClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda _self: _PlanningClickHouse())
    monkeypatch.setattr(RuleCreationService, "_rule_client", lambda _self: runner)

    resp = held.post(path, json=body)

    assert resp.is_success, resp.text
    assert [sql for sql, _settings in runner.sent if "PLAN SELECT _org_id" in sql]
