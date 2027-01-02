#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_rules_condition.py
#  Purpose:      A rule written as a condition: create, update, read back, and the preview
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A rule stores its structured condition beside the SQL it compiles to.

The preview runs the save's own checks and writes nothing, and a hunt list filters
by the rule it runs.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from common.hunt_files import plant_hunt, store_rule_file

from dfe_engine.api.deps import get_hunt_config_registry, get_rule_registry
from dfe_engine.hunts.rule_creation_service import RuleCreationService
from dfe_engine.hunts.rule_model import Rule

pytestmark = pytest.mark.usefixtures("rule_sources")

RULES = "/api/v1/rules"
HUNTS = "/api/v1/hunts"
ORGS = "/api/v1/orgs"

_CONDITION = {
    "all": [
        {"field": "user.name", "value": "bob"},
        {"field": "attempts", "operator": "gte", "value": 5},
    ]
}
_COLUMNS = [
    ("_org_id", "String"),
    ("_uuid", "UUID"),
    ("_timestamp", "DateTime64(3)"),
    ("host", "String"),
    ("_json", "JSON"),
]


class _ClickHouse:
    """Reports the source's columns, parses every rule, and counts 100 events with 2 matches."""

    def __init__(self) -> None:
        self.previews: list[str] = []
        self.columns_readable = True
        self.json_paths = ["user.name", "attempts"]

    def command(self, *_args, **_kwargs) -> None:
        """Answer the parse and plan checks."""

    def query(self, sql: str, **_kwargs) -> SimpleNamespace:
        """Answer the column and JSON path reads, and record and count a preview."""
        if "system.columns" in sql:
            if not self.columns_readable:
                raise ConnectionError("clickhouse is down")
            return SimpleNamespace(result_rows=_COLUMNS)
        if "distinctJSONPaths" in sql:
            return SimpleNamespace(result_rows=[(self.json_paths,)])
        self.previews.append(sql)
        return SimpleNamespace(result_rows=[(100, 2)])


@pytest.fixture
def clickhouse(monkeypatch) -> _ClickHouse:
    recording = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda _self: recording)
    monkeypatch.setattr(RuleCreationService, "_rule_client", lambda _self: recording)
    return recording


def _rule(name: str = "bob_attempts", **fields) -> dict:
    return {"name": name, "severity": "high", "source": "windows-audit", **fields}


def _created(client, headers, **fields):
    resp = client.post(RULES, json=_rule(condition=_CONDITION, **fields), headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestCreateWithACondition:
    def test_the_engine_compiles_it_and_stores_both(self, client, admin_headers, clickhouse):
        created = _created(client, admin_headers)

        rule = created["rule"]
        assert rule["condition"]["all"][0] == {
            "field": "user.name",
            "operator": "equals",
            "value": "bob",
            "negate": False,
            "all": [],
            "any": [],
        }
        assert rule["original_sql"].startswith("SELECT * FROM `dfe`.`windows-audit` WHERE ")
        assert rule["source_db"] == "dfe"
        assert rule["source_table"] == "windows-audit"
        assert "_json.`user`.`name`.:String = 'bob'" in rule["where_clause"]
        assert created["cost_estimate"]["estimated_rows"] == 2

    def test_it_reads_back_as_written(self, client, admin_headers, clickhouse):
        written = _created(client, admin_headers)["rule"]["condition"]

        read = client.get(f"{RULES}/bob_attempts", headers=admin_headers).json()

        assert read["condition"] == written
        assert "attempts" in read["where_clause"]

    def test_the_stored_condition_holds_only_what_was_set(self):
        rule = Rule(
            rule_id="r",
            name="r",
            condition={"all": [{"field": "a", "value": "x"}, {"field": "b", "operator": "exists"}]},
        )

        assert rule.model_dump()["condition"] == {
            "all": [
                {"field": "a", "operator": "equals", "value": "x"},
                {"field": "b", "operator": "exists"},
            ]
        }
        assert Rule.model_validate(rule.model_dump()).condition == rule.condition

    def test_a_field_is_a_column_where_the_table_has_one(self, client, admin_headers, clickhouse):
        body = _rule(condition={"field": "host", "operator": "in", "value": ["a", "b"]})

        resp = client.post(RULES, json=body, headers=admin_headers)

        assert resp.status_code == 201, resp.text
        assert resp.json()["rule"]["where_clause"] == "(`host` IN ('a', 'b'))"

    def test_a_rule_written_as_a_where_has_no_condition(self, client, admin_headers):
        resp = client.post(
            RULES, json=_rule(where_clause="severity = 'high'"), headers=admin_headers
        )

        assert resp.status_code == 201, resp.text
        assert resp.json()["rule"]["condition"] is None

    def test_a_path_the_recent_rows_never_carried_is_a_warning_not_a_refusal(
        self, client, admin_headers, clickhouse
    ):
        clickhouse.json_paths = ["attempts"]

        resp = client.post(RULES, json=_rule(condition=_CONDITION), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        warnings = resp.json()["rule"]["warnings"]
        assert any("_json.user.name did not appear" in warning for warning in warnings), warnings

    def test_a_path_the_recent_rows_carry_is_not_warned(self, client, admin_headers, clickhouse):
        resp = client.post(RULES, json=_rule(condition=_CONDITION), headers=admin_headers)

        assert not any("did not appear" in w for w in resp.json()["rule"]["warnings"])

    def test_no_recent_rows_leaves_the_paths_unchecked(self, client, admin_headers, clickhouse):
        clickhouse.json_paths = []

        resp = client.post(RULES, json=_rule(condition=_CONDITION), headers=admin_headers)

        assert not any("did not appear" in w for w in resp.json()["rule"]["warnings"])


class TestUpdateWithACondition:
    def test_a_condition_is_replaced_by_another(self, client, admin_headers, clickhouse):
        _created(client, admin_headers)
        replacement = {"field": "host", "value": "alpha"}

        resp = client.put(
            f"{RULES}/bob_attempts", json=_rule(condition=replacement), headers=admin_headers
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["rule"]["condition"]["field"] == "host"
        assert resp.json()["rule"]["where_clause"] == "(`host` = 'alpha')"

    def test_a_where_replaces_a_condition_and_drops_it(self, client, admin_headers, clickhouse):
        _created(client, admin_headers)

        resp = client.put(
            f"{RULES}/bob_attempts",
            json=_rule(where_clause="severity = 'high'"),
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert (
            client.get(f"{RULES}/bob_attempts", headers=admin_headers).json()["condition"] is None
        )

    def test_sql_replaces_a_condition_and_drops_it(self, client, admin_headers, clickhouse):
        _created(client, admin_headers)
        sql = "SELECT * FROM dfe.`windows-audit` WHERE severity = 'high'"

        resp = client.put(f"{RULES}/bob_attempts", json=_rule(user_sql=sql), headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert (
            client.get(f"{RULES}/bob_attempts", headers=admin_headers).json()["condition"] is None
        )

    def test_a_condition_reads_the_source_the_rule_already_has(
        self, client, admin_headers, clickhouse
    ):
        sql = "SELECT * FROM dfe.`windows-audit` WHERE severity = 'high'"
        created = client.post(RULES, json=_rule("by_sql", user_sql=sql), headers=admin_headers)
        assert created.status_code == 201, created.text
        body = {"name": "by_sql", "condition": {"field": "host", "value": "alpha"}}

        resp = client.put(f"{RULES}/by_sql", json=body, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["rule"]["source_table"] == "windows-audit"

    def test_a_condition_on_a_stored_table_no_source_carries_is_refused(
        self, client, admin_headers, clickhouse
    ):
        get_rule_registry().save(
            Rule(rule_id="bare", name="bare", where_clause="x = 1", source_table="unregistered")
        )

        resp = client.put(
            f"{RULES}/bare",
            json={"name": "bare", "condition": {"field": "host", "value": "a"}},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert "name the source" in resp.text

    def test_a_condition_on_a_stored_table_a_source_carries_reads_that_source(
        self, client, admin_headers, clickhouse
    ):
        get_rule_registry().save(
            Rule(rule_id="bare", name="bare", where_clause="x = 1", source_table="events")
        )

        resp = client.put(
            f"{RULES}/bare",
            json={"name": "bare", "condition": {"field": "host", "value": "a"}},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["rule"]["source"] == "events"


class TestARefusedWriteSavesNothing:
    @pytest.mark.parametrize(
        ("fields", "code", "mentions"),
        [
            (
                {"where_clause": "x = 1"},
                "validation_error",
                "one of the three",
            ),
            ({"condition": None}, "validation_error", "one of the three"),
            ({"source": None}, "validation_error", "source"),
            ({"source": "dfe.windows-audit"}, "invalid_sql", "a label, not a <db>.<table>"),
            ({"source": "a b"}, "invalid_sql", "is not a table label"),
            (
                {"condition": {"field": "_nothing", "value": "x"}},
                "invalid_sql",
                "no column '_nothing'",
            ),
            (
                {"condition": {"field": "host.name", "value": "x"}},
                "invalid_sql",
                "names nothing inside it",
            ),
            ({"condition": {"field": "a b", "value": "x"}}, "validation_error", "not a column"),
            (
                {"condition": {"field": "a", "operator": "gt", "value": "yesterday"}},
                "validation_error",
                "ISO 8601",
            ),
            (
                {"condition": {"field": "_uuid", "operator": "exists"}},
                "rule_matches_everything",
                "every event",
            ),
            (
                {"condition": {"field": "_timestamp", "operator": "gt", "value": "2026-01-01"}},
                "invalid_sql",
                "bounds time for every rule",
            ),
            (
                {
                    "condition": {
                        "all": [
                            {"field": "host", "value": "a"},
                            {"field": "_timestamp", "operator": "lte", "value": 1700000000},
                        ]
                    }
                },
                "invalid_sql",
                "bounds time for every rule",
            ),
            (
                {
                    "condition": {
                        "field": "_timestamp",
                        "operator": "lt",
                        "value": "2026-01-01",
                        "negate": True,
                    }
                },
                "invalid_sql",
                "bounds time for every rule",
            ),
            (
                {
                    "condition": {
                        "negate": True,
                        "any": [
                            {"field": "host", "value": "a"},
                            {"field": "_timestamp", "operator": "gte", "value": 1700000000},
                        ],
                    }
                },
                "invalid_sql",
                "bounds time for every rule",
            ),
            (
                {"condition": {"field": "a", "operator": "in", "value": ["\\" * 1024] * 128}},
                "invalid_sql",
                "bytes of SQL",
            ),
            ({"source_type": "hyperdx"}, "validation_error", "source_type"),
            (
                {"condition": {"field": "a", "value": "{window}"}},
                "validation_error",
                "which the runner fills in",
            ),
        ],
        ids=[
            "where and condition",
            "neither",
            "no source",
            "source with a database",
            "source that is no label",
            "unknown header column",
            "path inside a plain column",
            "field that is no path",
            "date that is no date",
            "condition that matches everything",
            "time column against a date",
            "time column against a number in a group",
            "negated time column against a date",
            "time column in a negated group",
            "operands that quote past the SQL cap",
            "hyperdx source type",
            "operand carrying a runner placeholder",
        ],
    )
    def test_create(self, client, admin_headers, clickhouse, fields, code, mentions):
        body = _rule(condition=_CONDITION)
        body.update(fields)

        resp = client.post(RULES, json=body, headers=admin_headers)

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == code
        assert mentions in resp.text
        assert client.get(f"{RULES}/bob_attempts", headers=admin_headers).status_code == 404

    def test_a_condition_is_not_guessed_when_the_columns_cannot_be_read(
        self, client, admin_headers, clickhouse
    ):
        clickhouse.columns_readable = False

        resp = client.post(RULES, json=_rule(condition=_CONDITION), headers=admin_headers)

        assert resp.status_code == 422, resp.text
        assert "ClickHouse could not be read for the columns of dfe.windows-audit" in resp.text
        assert client.get(f"{RULES}/bob_attempts", headers=admin_headers).status_code == 404

    def test_an_update_keeps_the_stored_rule(self, client, admin_headers, clickhouse):
        before = _created(client, admin_headers)["rule"]
        body = _rule(condition={"field": "_nothing", "value": "x"})

        resp = client.put(f"{RULES}/bob_attempts", json=body, headers=admin_headers)

        assert resp.status_code == 422, resp.text
        assert (
            client.get(f"{RULES}/bob_attempts", headers=admin_headers).json()["condition"]
            == (before["condition"])
        )


class TestPreview:
    def test_it_answers_what_a_save_would_and_writes_nothing(
        self, client, admin_headers, clickhouse
    ):
        resp = client.post(
            f"{RULES}/preview",
            json={"source": "windows-audit", "condition": _CONDITION},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["user_sql"].startswith("SELECT * FROM `dfe`.`windows-audit` WHERE ")
        assert (body["source_db"], body["source_table"]) == ("dfe", "windows-audit")
        assert "_json.`user`.`name`.:String = 'bob'" in body["where_clause"]
        assert body["sql_errors"] == []
        assert body["matches_everything"] is None
        assert body["cost_estimate"]["estimated_rows"] == 2
        assert client.get(RULES, headers=admin_headers).json()["items"] == []

    def test_it_compiles_what_a_save_stores(self, client, admin_headers, clickhouse):
        previewed = client.post(
            f"{RULES}/preview",
            json={"source": "windows-audit", "condition": _CONDITION},
            headers=admin_headers,
        ).json()

        saved = _created(client, admin_headers)["rule"]

        assert previewed["user_sql"] == saved["original_sql"]
        assert previewed["where_clause"] == saved["where_clause"]

    @pytest.mark.parametrize(
        ("cel_filter", "cel_sql"),
        [
            ("host != 'b'", "host != 'b'"),
            (
                "amount > 10",
                "coalesce(_json.amount.:Int64 > 10, _json.amount.:UInt64 > 10, "
                "_json.amount.:Float64 > 10)",
            ),
        ],
        ids=["column", "no-column-reads-json"],
    )
    def test_a_cel_filter_is_anded_in_as_on_save(
        self, client, admin_headers, clickhouse, cel_filter, cel_sql
    ):
        body = {
            "source": "windows-audit",
            "condition": {"field": "host", "value": "a"},
            "cel_filter": cel_filter,
        }

        previewed = client.post(f"{RULES}/preview", json=body, headers=admin_headers).json()

        assert previewed["where_clause"] == f"((`host` = 'a')) AND ({cel_sql})"
        assert previewed["sql_errors"] == []

    @pytest.mark.parametrize(
        ("body", "in_errors"),
        [
            ({"source": "windows-audit", "condition": {"field": "_nothing", "value": "x"}}, True),
            ({"source": "dfe.windows-audit", "condition": {"field": "a", "value": "x"}}, True),
            (
                {
                    "source": "windows-audit",
                    "condition": {"field": "a", "value": "x"},
                    "cel_filter": "amount >",
                },
                True,
            ),
        ],
        ids=["unknown column", "source with a database", "cel that does not parse"],
    )
    def test_a_condition_a_save_refuses_is_answered_with_its_reasons(
        self, client, admin_headers, clickhouse, body, in_errors
    ):
        resp = client.post(f"{RULES}/preview", json=body, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert bool(resp.json()["sql_errors"]) is in_errors
        assert resp.json()["cost_estimate"] is None

    def test_a_condition_that_matches_everything_says_why(self, client, admin_headers, clickhouse):
        body = {"source": "windows-audit", "condition": {"field": "_uuid", "operator": "exists"}}

        resp = client.post(f"{RULES}/preview", json=body, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert "every event" in resp.json()["matches_everything"]
        assert resp.json()["cost_estimate"] is None

    def test_a_time_bound_a_save_would_drop_is_reported_not_previewed(
        self, client, admin_headers, clickhouse
    ):
        body = {
            "source": "windows-audit",
            "condition": {"field": "_timestamp", "operator": "gt", "value": "2026-01-01"},
        }

        resp = client.post(f"{RULES}/preview", json=body, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert "bounds time for every rule" in resp.json()["sql_errors"][0]["message"]
        assert resp.json()["cost_estimate"] is None

    @pytest.mark.parametrize(
        "body",
        [
            {"source": "windows-audit"},
            {"condition": {"field": "a", "value": "x"}},
            {
                "source": "windows-audit",
                "condition": {"field": "a", "operator": "regex", "value": "x"},
            },
            {"source": "windows-audit", "condition": {"field": "a", "not": True, "value": "x"}},
            {"source": "windows-audit", "condition": {"field": "a b", "value": "x"}},
            {"source": "windows-audit", "condition": {"all": []}},
        ],
        ids=[
            "no condition",
            "no source",
            "operator no rule takes",
            "unknown key",
            "field that is no path",
            "empty group",
        ],
    )
    def test_a_body_that_is_no_condition_is_422(self, client, admin_headers, body):
        resp = client.post(f"{RULES}/preview", json=body, headers=admin_headers)

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "validation_error"

    def test_it_counts_the_orgs_of_the_hunts_that_run_the_rule(
        self, client, admin_headers, clickhouse
    ):
        org = client.post(ORGS, json={"name": "acme", "org_ids": ["acme-1"]}, headers=admin_headers)
        assert org.status_code == 201, org.text
        plant_hunt(
            get_hunt_config_registry(),
            "windows_hunt",
            ["bob_attempts"],
            source="dfe.windows-audit",
            customers={"acme": ["acme-1"]},
        )

        def counted(**extra) -> int:
            clickhouse.previews.clear()
            body = {"source": "windows-audit", "condition": _CONDITION, **extra}
            assert (
                client.post(f"{RULES}/preview", json=body, headers=admin_headers).status_code == 200
            )
            return sum(sql.count("_org_id IN ('acme-1')") for sql in clickhouse.previews)

        assert counted(name="bob_attempts") == 2
        assert counted(hunt_name="windows_hunt") == 2
        assert counted() == 0

    def test_an_edit_counts_the_hunt_the_stored_rule_names(self, client, admin_headers, clickhouse):
        org = client.post(ORGS, json={"name": "acme", "org_ids": ["acme-1"]}, headers=admin_headers)
        assert org.status_code == 201, org.text
        plant_hunt(
            get_hunt_config_registry(),
            "windows_hunt",
            ["another_rule"],
            source="dfe.windows-audit",
            customers={"acme": ["acme-1"]},
        )
        _created(client, admin_headers, hunt_name="windows_hunt")
        clickhouse.previews.clear()

        body = {"source": "windows-audit", "condition": _CONDITION, "name": "bob_attempts"}
        assert client.post(f"{RULES}/preview", json=body, headers=admin_headers).status_code == 200
        preview_sql = clickhouse.previews[-1]
        clickhouse.previews.clear()
        update = _rule(condition=_CONDITION)
        update.pop("name")
        assert (
            client.put(f"{RULES}/bob_attempts", json=update, headers=admin_headers).status_code
            == 200
        )

        assert preview_sql.count("_org_id IN ('acme-1')") == 2
        assert preview_sql == clickhouse.previews[-1]


class TestHuntsByRule:
    @pytest.fixture
    def hunts(self, client, admin_headers, api_settings) -> None:
        for rule in ("alpha", "beta", "alpha_two"):
            store_rule_file(Path(api_settings.hunts.rules_dir), rule)
        org = client.post(ORGS, json={"name": "acme", "org_ids": ["acme-1"]}, headers=admin_headers)
        assert org.status_code == 201, org.text
        base = {
            "cron": "*/5 * * * *",
            "customers": ["acme"],
            "global_target_table_name": "dfe.detection",
        }
        for name, rules in {
            "hunt_a": ["alpha", "beta"],
            "hunt_b": ["beta"],
            "hunt_c": ["alpha_two"],
        }.items():
            resp = client.post(
                HUNTS,
                json={**base, "name": name, "rules": rules, "global_source_table_name": "dfe.main"},
                headers=admin_headers,
            )
            assert resp.status_code == 201, resp.text

    @pytest.mark.parametrize(
        ("rule", "expected"),
        [
            ("alpha", ["hunt_a"]),
            ("beta", ["hunt_a", "hunt_b"]),
            ("alpha_two", ["hunt_c"]),
            ("alp", []),
            ("ALPHA", []),
            ("nothing", []),
            ("", []),
        ],
    )
    def test_the_list_keeps_the_hunts_that_run_exactly_that_rule(
        self, client, admin_headers, hunts, rule, expected
    ):
        resp = client.get(HUNTS, params={"rule": rule}, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert sorted(item["name"] for item in resp.json()["items"]) == expected

    def test_without_the_filter_every_hunt_is_listed(self, client, admin_headers, hunts):
        resp = client.get(HUNTS, headers=admin_headers)

        assert len(resp.json()["items"]) == 3


def test_a_v2_edit_keeps_where_a_v1_rule_reads(client, admin_headers, clickhouse):
    _created(client, admin_headers, hunt_name="windows_hunt")

    edit = {"severity": "low", "where_clause": "host = 'a'"}
    resp = client.put("/api/v1/rules-v2/bob_attempts", json=edit, headers=admin_headers)

    assert resp.status_code == 200, resp.text
    stored = get_rule_registry().get("bob_attempts")
    assert (stored.source, stored.source_db, stored.source_table, stored.hunt_name) == (
        "windows-audit",
        "dfe",
        "windows-audit",
        "windows_hunt",
    )
    assert stored.severity == "low"


def test_a_v2_preview_compiles_a_match_as_the_v2_save_stores_it(client, admin_headers, clickhouse):
    condition = {"field": "host", "value": "web-1"}

    preview = client.post(
        "/api/v1/rules-v2/preview",
        json={"source": "windows-audit", "condition": condition},
        headers=admin_headers,
    )
    saved = client.post(
        "/api/v1/rules-v2", json={"name": "on_host", "match": condition}, headers=admin_headers
    )

    assert preview.status_code == 200, preview.text
    assert saved.status_code == 201, saved.text
    assert preview.json()["where_clause"] == get_rule_registry().get("on_host").where_clause
