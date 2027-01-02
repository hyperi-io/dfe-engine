"""The v2 rule contract: a description, and either a CEL filter or a WHERE fragment."""

from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import Request
from pydantic import ValidationError
from scalo.api import ProblemError

from dfe_engine.api.deps import AuthContext
from dfe_engine.api.v1 import rulesV2
from dfe_engine.api.v1.rulesV2 import (
    RuleV2CreateRequest,
    RuleV2FromHyperdxRequest,
    RuleV2Response,
    RuleV2RunRequest,
    RuleV2RunRule,
    RuleV2Summary,
    SqlValidationRequest,
    SqlValidationResponse,
    _associated_hunt_counts,
    _refuse_detection,
    _rule_from_write,
    _rule_to_response,
    _run_rule_request,
    _run_stored_rule,
    _with_source_table,
    validate_rule_sql,
)
from dfe_engine.hunts.rule_condition import RuleCondition
from dfe_engine.hunts.rule_creation_service import RuleCreationService
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleNotFoundError, RuleRegistry
from dfe_engine.settings import DFESettings
from dfe_engine.source.models import Source, SourceMatch, SourceTransform
from dfe_engine.source.registry import SourceNotFoundError
from dfe_engine.yaml_utils import yaml_load


class _Hunts:
    lookup_databases: list[str] = []


class _Settings:
    hunts = _Hunts()


def _settings() -> DFESettings:
    """A stand-in carrying only the hunt fields these paths read."""
    return cast(DFESettings, _Settings())


def _nobody() -> AuthContext:
    """These paths never read the caller."""
    return cast(AuthContext, None)


def _validate(sql: str) -> SqlValidationResponse:
    """The check a caller who reads every org gets."""
    auth = SimpleNamespace(enabled=False)
    state = SimpleNamespace(settings=SimpleNamespace(auth=auth))
    return validate_rule_sql(
        SqlValidationRequest(sql=sql),
        user=AuthContext(user_id="admin", roles=["admin"]),
        settings=_settings(),
        request=cast(Request, SimpleNamespace(app=SimpleNamespace(state=state))),
    )


def test_validate_fills_the_source_placeholder_with_the_landing_table():
    sql = "SELECT * FROM {{source}} WHERE severity = 'high'"
    deployment = cast(
        DFESettings,
        SimpleNamespace(clickhouse=SimpleNamespace(effective_data_database="tenant")),
    )
    assert (
        _with_source_table(sql, deployment)
        == "SELECT * FROM `tenant`.`main` WHERE severity = 'high'"
    )
    assert "{{source}}" in _with_source_table(
        "SELECT * FROM dfe.main WHERE msg = '{{source}}'", _settings()
    )

    result = _validate(sql)

    assert result.valid is True
    assert result.errors == []


def test_a_source_placeholder_is_not_planned_against_the_landing_table(monkeypatch):
    """A column the landing table lacks is the hunt's source's column, not invalid SQL."""

    class _ClickHouse:
        def command(self, sql, **_kwargs):
            if sql.startswith("EXPLAIN PLAN"):
                raise RuntimeError(
                    "Code: 47. DB::Exception: Unknown expression or function identifier `test` "
                    "in scope SELECT 1 FROM dfe.main WHERE test = 'test'."
                )

        def query(self, _sql, **_kwargs):
            return type("Result", (), {"result_rows": [(0, 0)]})()

    monkeypatch.setattr(RuleCreationService, "_query_client", lambda _self: _ClickHouse())
    sql = "SELECT * FROM {{source}} WHERE test = 'test'"

    checked = _validate(sql)
    rule, errors = _rule_from_write(
        _settings(),
        RuleV2CreateRequest(name="placeholder", user_sql=sql),
        rule_id="placeholder",
        display_name="Placeholder",
        description=None,
        tenant_ids=None,
    )

    assert checked.valid is True
    assert errors == []
    assert rule.where_clause == "test = 'test'"

    named = _validate("SELECT * FROM dfe.main WHERE test = 'test'")
    assert named.valid is False
    [error] = named.errors
    assert error.message == (
        "`test` is not a column of this source's table. "
        "A field that isn't promoted to a column is read as `_json.test`."
    )
    assert (error.clickhouse_code, error.clickhouse_error) == (47, "UNKNOWN_IDENTIFIER")


def test_create_accepts_a_where_fragment_and_an_optional_description():
    body = RuleV2CreateRequest(
        name="certutil",
        display_name="Certutil",
        description="  Certutil abuse  ",
        where_clause="  WHERE process_name = 'certutil.exe'  ",
    )
    assert body.description == "Certutil abuse"
    assert body.where_clause == "WHERE process_name = 'certutil.exe'"
    assert body.cel_filter is None

    rule, errors = _rule_from_write(
        _settings(),
        body,
        rule_id="certutil",
        display_name="Certutil",
        description=body.description,
        tenant_ids=None,
    )
    assert errors == []
    assert rule.where_clause == "process_name = 'certutil.exe'"
    assert rule.cel_filter is None
    assert rule.description == "Certutil abuse"
    assert rule.source is None
    assert rule.source_db is None
    assert rule.source_table is None
    assert rule.hunt_name is None
    assert rule.original_sql == ""


def test_create_accepts_a_cel_filter_without_sql():
    body = RuleV2CreateRequest(name="high_value", cel_filter='severity == "critical"')
    rule, errors = _rule_from_write(
        _settings(),
        body,
        rule_id="high_value",
        display_name="High Value",
        description=None,
        tenant_ids=None,
    )
    assert errors == []
    assert rule.cel_filter == 'severity == "critical"'
    assert rule.source_type is None
    assert _rule_to_response(rule).source_type is None
    assert rule.where_clause
    assert "SELECT" not in rule.where_clause.upper()
    assert rule.original_sql == ""
    assert rule.hunt_name is None
    assert rule.source is None


def test_create_requires_exactly_one_detection():
    with pytest.raises(ValidationError, match="one of them"):
        RuleV2CreateRequest(name="bare")
    with pytest.raises(ValidationError, match="one of them"):
        RuleV2CreateRequest(
            name="both",
            where_clause="severity = 'high'",
            cel_filter='severity == "critical"',
        )
    with pytest.raises(ValidationError, match="one of them"):
        RuleV2CreateRequest(
            name="sql_and_match",
            user_sql="SELECT * FROM dfe.main WHERE severity = 'high'",
            match={"field": "severity", "value": "high"},
        )


def test_create_refuses_a_full_query_and_the_removed_fields():
    with pytest.raises(ValidationError, match="not a full SQL statement"):
        RuleV2CreateRequest(
            name="raw",
            where_clause="SELECT * FROM dfe.main WHERE severity = 'high'",
        )
    with pytest.raises(ValidationError):
        RuleV2CreateRequest(name="sourced", where_clause="severity = 'high'", source="windows")  # ty: ignore[unknown-argument]  # the removed field is the point of the test
    with pytest.raises(ValidationError):
        RuleV2CreateRequest(name="hunted", where_clause="severity = 'high'", hunt_name="windows")  # ty: ignore[unknown-argument]  # the removed field is the point of the test


def test_create_accepts_the_source_placeholder_validate_accepts():
    sql = "SELECT *\nFROM {{source}} WHERE severity = 'high'"
    body = RuleV2CreateRequest(name="high", user_sql=sql)
    checked = _validate(sql)
    rule, errors = _rule_from_write(
        _settings(),
        body,
        rule_id="high",
        display_name="High",
        description=None,
        tenant_ids=None,
    )

    assert checked.valid is True
    assert errors == []
    assert rule.where_clause == "severity = 'high'"
    assert rule.source_table is None
    assert rule.original_sql == sql
    assert _rule_to_response(rule).original_sql == sql


def test_user_sql_keeps_the_where_and_drops_the_table():
    body = RuleV2CreateRequest(
        name="high",
        user_sql="SELECT * FROM dfe.main WHERE severity = 'high'",
    )
    assert body.source_type == "raw"
    rule, errors = _rule_from_write(
        _settings(),
        body,
        rule_id="high",
        display_name="High",
        description=None,
        tenant_ids=None,
    )
    assert errors == []
    assert rule.where_clause == "severity = 'high'"
    assert rule.source is None
    assert rule.source_db is None
    assert rule.source_table is None
    assert rule.original_sql == "SELECT * FROM dfe.main WHERE severity = 'high'"
    assert rule.condition is None
    response = _rule_to_response(rule)
    assert response.match is None
    assert response.source_type == "raw"
    assert response.original_sql == rule.original_sql


def test_hyperdx_user_sql_is_sanitized_to_the_where():
    rendered = (
        "SELECT _timestamp,_json FROM dfe.main "
        "WHERE (toString(_json.event_type) = 'login_failure') "
        "ORDER BY _timestamp DESC LIMIT 100"
    )
    body = RuleV2CreateRequest(name="search", source_type="hyperdx", user_sql=rendered)
    rule, errors = _rule_from_write(
        _settings(),
        body,
        rule_id="search",
        display_name="Search",
        description="From Search",
        tenant_ids=None,
    )
    assert errors == []
    assert "login_failure" in rule.where_clause
    assert "ORDER" not in rule.where_clause.upper()
    assert "LIMIT" not in rule.where_clause.upper()
    assert rule.source_table is None
    assert rule.description == "From Search"
    assert rule.original_sql == rendered
    detail = _rule_to_response(rule)
    assert detail.source_type == "hyperdx"
    assert detail.original_sql == rendered


def test_hyperdx_source_type_applies_only_to_user_sql():
    with pytest.raises(ValidationError, match="user_sql"):
        RuleV2CreateRequest(name="cel", source_type="hyperdx", cel_filter='severity == "high"')


def test_hyperdx_create_accepts_user_sql_or_raw_sql():
    by_user_sql = RuleV2FromHyperdxRequest(
        user_sql="SELECT * FROM dfe.main WHERE severity = 'high'"
    )
    by_raw_sql = RuleV2FromHyperdxRequest(raw_sql="SELECT * FROM dfe.main WHERE severity = 'high'")
    assert by_user_sql.sql == by_raw_sql.sql
    with pytest.raises(ValidationError, match="raw_sql' or 'user_sql"):
        RuleV2FromHyperdxRequest()
    with pytest.raises(ValidationError, match="raw_sql' or 'user_sql"):
        RuleV2FromHyperdxRequest(
            user_sql="SELECT * FROM dfe.main WHERE x = 1",
            raw_sql="SELECT * FROM dfe.main WHERE y = 1",
        )


def test_match_compiles_like_a_source_match():
    body = RuleV2CreateRequest(
        name="certutil",
        description="Certutil abuse",
        match={
            "all": [
                {"field": "process_name", "value": "certutil.exe"},
                {"field": "event.category", "operator": "exists"},
            ]
        },
    )
    rule, errors = _rule_from_write(
        _settings(),
        body,
        rule_id="certutil",
        display_name="Certutil",
        description=body.description,
        tenant_ids=None,
    )
    assert errors == []
    assert rule.condition is not None
    assert rule.condition.all[0].field == "process_name"
    assert rule.condition.all[0].operator == "equals"
    assert "_json.`process_name`.:String = 'certutil.exe'" in rule.where_clause
    assert "event`.`category" in rule.where_clause
    assert rule.source is None
    assert rule.original_sql == ""
    response = _rule_to_response(rule)
    assert response.match == rule.condition
    assert response.source_type is None
    assert response.description == "Certutil abuse"


def test_a_tautology_is_refused_before_save():
    body = RuleV2CreateRequest(name="all", where_clause="1 = 1")
    rule, errors = _rule_from_write(
        _settings(),
        body,
        rule_id="all",
        display_name="All",
        description=None,
        tenant_ids=None,
    )
    assert errors == []
    with pytest.raises(ProblemError, match="matches every event"):
        _refuse_detection(rule, errors)


def test_a_title_no_detection_can_have_is_refused_before_save():
    body = RuleV2CreateRequest(name="long", where_clause="a = 1")
    rule, errors = _rule_from_write(
        _settings(),
        body,
        rule_id="long",
        display_name="x" * 100_000,
        description=None,
        tenant_ids=None,
    )
    assert errors == []
    with pytest.raises(ProblemError, match="can't carry"):
        _refuse_detection(rule, errors)


def test_description_round_trips_and_the_list_has_no_source_or_hunt(tmp_path):
    reg = RuleRegistry(rules_directory=tmp_path, writable=True, refresh_interval=0)
    try:
        rule = Rule(
            rule_id="described",
            name="Described",
            description="Looks for certutil",
            severity="high",
            where_clause="process_name = 'certutil.exe'",
        )
        reg.save(rule)
        stored = yaml_load(tmp_path / "described.yaml")
        assert stored["description"] == "Looks for certutil"
        assert stored.get("hunt_name") is None
        loaded = reg.get("described")
        assert loaded.description == "Looks for certutil"
        assert loaded.source_type is None
        assert _rule_to_response(loaded).source_type is None
        reg.save(
            Rule(
                rule_id="from_search",
                name="From Search",
                severity="medium",
                where_clause="severity = 'high'",
                source_type="hyperdx",
            )
        )
        detail = _rule_to_response(reg.get("from_search"))
        assert detail.source_type == "hyperdx"
        assert detail.original_sql == ""
        reg.save(
            Rule(
                rule_id="from_sql",
                name="From SQL",
                severity="high",
                where_clause="`aws-guardduty`.severity >= 7",
                source_type="raw",
                original_sql="SELECT * FROM dfe.`aws-guardduty` WHERE `aws-guardduty`.severity >= 7",
            )
        )
        sql_detail = _rule_to_response(reg.get("from_sql"))
        assert sql_detail.original_sql.startswith("SELECT * FROM dfe.`aws-guardduty`")
        listed = reg.list_rules()
        assert listed[0]["description"] == "Looks for certutil"
    finally:
        reg.close()

    summary = RuleV2Summary.model_validate(
        {
            "name": "described",
            "display_name": "Described",
            "description": "",
            "severity": "high",
            "source": "windows",
            "hunt_name": "windows",
            "created_at": "2026-01-01T00:00:00+00:00",
        }
    )
    assert summary.description is None
    assert "source" not in RuleV2Summary.model_fields
    assert "hunt_name" not in RuleV2Summary.model_fields
    assert "source_db" not in RuleV2Response.model_fields


def test_list_and_detail_count_the_hunts_that_name_a_rule():
    class _Hunts:
        def list_hunts(self):
            return [
                {"name": "one", "rules": ["high", "high", ""]},
                {"name": "two", "rules": ["other"]},
                {"name": "three", "rules": ["high"]},
            ]

    counts = _associated_hunt_counts(_Hunts())

    assert counts == {"high": 2, "other": 1}
    assert _associated_hunt_counts(None) == {}
    summary = RuleV2Summary.model_validate(
        {
            "name": "high",
            "display_name": "High",
            "severity": "high",
            "created_at": "2026-01-01T00:00:00+00:00",
            "associated_hunt_count": counts["high"],
        }
    )
    detail = _rule_to_response(
        Rule(
            rule_id="high",
            name="High",
            severity="high",
            where_clause="severity = 'high'",
        ),
        associated_hunt_count=counts["high"],
    )

    assert summary.associated_hunt_count == 2
    assert detail.associated_hunt_count == 2


class _ClickHouse:
    """Counts the preview, then returns one matching row for the run."""

    def __init__(self, *, fail: BaseException | None = None, fail_preview: bool = False):
        self.fail = fail
        self.fail_preview = fail_preview
        self.ran: list[tuple[str, dict]] = []

    def query(self, sql, **kwargs):
        self.ran.append((sql, kwargs))
        if "dfe_total" in sql:
            if self.fail_preview and self.fail is not None:
                raise self.fail
            return SimpleNamespace(result_rows=[(10, 2)])
        if self.fail is not None:
            raise self.fail
        return SimpleNamespace(column_names=["severity"], result_rows=[("high",)])

    def command(self, _sql, **_kwargs):
        return None


class _Rows(_ClickHouse):
    """Returns *count* matching rows for the run."""

    def __init__(self, count: int):
        super().__init__()
        self.count = count

    def query(self, sql, **kwargs):
        if "dfe_total" in sql:
            return super().query(sql, **kwargs)
        self.ran.append((sql, kwargs))
        return SimpleNamespace(column_names=["n"], result_rows=[(i,) for i in range(self.count)])


class _Rules:
    def __init__(self, where: str = "severity = 'high'"):
        self.rule = Rule(rule_id="high", name="High", where_clause=where)

    def get(self, name: str):
        if name != "high":
            raise RuleNotFoundError(name)
        return self.rule


class _Sources:
    def get_source(self, name: str):
        if name != "filebeat":
            raise SourceNotFoundError(name)
        return Source(  # ty: ignore[pydantic-discarded-extra-argument]
            source=name,
            match=SourceMatch(field="f", value="v"),
            transform=SourceTransform(engine="vector"),
        )


def _run(**overrides):
    client = overrides.pop("client", _ClickHouse())
    return _run_stored_rule(
        name=overrides.pop("name", "high"),
        source_name=overrides.pop("source_name", "filebeat"),
        cost_window_minutes=overrides.pop("cost_window_minutes", 15),
        tenant_ids=overrides.pop("tenant_ids", None),
        settings=_settings(),
        registry=overrides.pop("registry", _Rules()),
        sources=overrides.pop("sources", _Sources()),
        schemas=None,
        **overrides,
    ), client


def test_an_on_demand_run_returns_the_estimate_the_rows_and_the_time(monkeypatch):
    """The estimate and the SELECT share the window, the source's table, and its match."""
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result, _client = _run(client=client)

    assert result.source == "filebeat"
    assert result.source_db == "dfe"
    assert result.source_table == "main"
    assert result.cost_window_minutes == 15
    assert result.cost_estimate.estimated_rows == 2
    assert result.cost_estimate.rows_in_window == 10
    assert result.cost_estimate.window_minutes == 15
    assert result.sql_errors == []
    assert result.columns == ["severity"]
    assert result.results == [{"severity": "high"}]
    assert result.execution_time_ms >= 0
    assert result.truncated is False
    preview, execution = client.ran
    for sql, _kwargs in (preview, execution):
        assert "INTERVAL 15 MINUTE" in sql
        assert "`dfe`.`main`" in sql
        assert "severity = 'high'" in sql
        assert "'v'" in sql
    assert execution[1]["settings"]["readonly"] == 1
    # One past the cap, so a result that fills it exactly is not called truncated.
    assert "LIMIT 1001" in execution[0]


@pytest.mark.parametrize(
    ("matched", "returned", "truncated"),
    [
        pytest.param(0, 0, False, id="none"),
        pytest.param(999, 999, False, id="under-the-cap"),
        pytest.param(1000, 1000, False, id="exactly-the-cap"),
        pytest.param(1001, 1000, True, id="past-the-cap"),
    ],
)
def test_a_run_is_truncated_only_when_more_rows_matched_than_the_cap(
    monkeypatch, matched, returned, truncated
):
    client = _Rows(matched)
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result, _client = _run(client=client)

    assert len(result.results) == returned
    assert result.truncated is truncated


def test_a_where_ending_in_a_line_comment_keeps_the_source_match(monkeypatch):
    """The comment ends at its newline, so the match and the closing brackets survive."""
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result, _client = _run(client=client, registry=_Rules(where="severity = 'high' -- noisy"))

    assert result.sql_errors == []
    for sql, _kwargs in client.ran:
        live = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
        assert "severity = 'high'" in live
        assert "'v'" in live
        assert live.count("(") == live.count(")")


def test_an_on_demand_run_is_held_to_the_callers_orgs(monkeypatch):
    """Both statements go out as the hunt runner's user, under ClickHouse's org row policies."""
    engine, runner = _ClickHouse(), _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: engine)
    monkeypatch.setattr(RuleCreationService, "_rule_client", lambda self: runner)

    result, _client = _run(client=engine, tenant_ids=["acme"])

    assert result.sql_errors == []
    assert engine.ran == []
    ran = [(sql, sent["settings"]) for sql, sent in runner.ran]
    assert ["'acme'" in sql for sql, _settings in ran] == [True, True]
    assert {(sent["role"], sent["SQL_current_tenant_id"], sent["readonly"]) for _, sent in ran} == {
        ("dfe_hunt_rule_role", "acme", 1)
    }


def test_an_on_demand_run_waits_for_the_hunt_runners_user(monkeypatch):
    engine = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: engine)
    monkeypatch.setattr(RuleCreationService, "_rule_client", lambda self: None)

    result, _client = _run(client=engine, tenant_ids=["acme"])

    not_ready = "the hunt runner's ClickHouse user is not ready yet"
    assert [error.message for error in result.sql_errors] == [f"The rule was not run: {not_ready}"]
    assert not_ready in result.cost_estimate.warnings[0]
    assert (result.results, engine.ran) == ([], [])


def test_an_on_demand_run_over_every_org_runs_as_the_engine(monkeypatch):
    engine, runner = _ClickHouse(), _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: engine)
    monkeypatch.setattr(RuleCreationService, "_rule_client", lambda self: runner)

    _run(client=engine, tenant_ids=None)

    assert ["role" in sent["settings"] for _sql, sent in engine.ran] == [False, False]
    assert runner.ran == []


_DRIVER_ERROR = (
    "Received ClickHouse exception, code: 60, server response: Code: 60. "
    "DB::Exception: Unknown table expression (UNKNOWN_TABLE) (for url http://127.0.0.1:8123)"
)


@pytest.mark.parametrize("preview_fails", [False, True], ids=["preview-counted", "preview-failed"])
def test_an_on_demand_run_surfaces_a_clickhouse_error_once_without_its_url(
    monkeypatch, preview_fails
):
    from clickhouse_connect.driver.exceptions import ClickHouseError

    client = _ClickHouse(fail=ClickHouseError(_DRIVER_ERROR), fail_preview=preview_fails)
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result, _client = _run(client=client)

    assert result.results == []
    assert result.columns == []
    assert result.execution_time_ms >= 0
    [error] = result.sql_errors
    assert error.message.startswith("Code: 60. DB::Exception: Unknown table expression")
    assert "for url" not in error.message
    assert "Received ClickHouse exception" not in error.message
    warnings = " ".join(result.cost_estimate.warnings or [])
    assert "Unknown table" not in warnings
    if preview_fails:
        assert result.cost_estimate.estimated_rows is None
    else:
        assert result.cost_estimate.estimated_rows == 2


_UNKNOWN_FIELD_ERROR = (
    "Received ClickHouse exception, code: 47, server response: Code: 47. DB::Exception: "
    "Unknown expression or function identifier `{name}` in scope SELECT * FROM "
    "dfe.`filebeat` WHERE ({name} = 'test'). (UNKNOWN_IDENTIFIER) (for url http://127.0.0.1:8123)"
)


@pytest.mark.parametrize("preview_fails", [False, True], ids=["preview-counted", "preview-failed"])
@pytest.mark.parametrize(
    ("name", "message"),
    [
        pytest.param(
            "test",
            "`test` is not a column of this source's table. "
            "A field that isn't promoted to a column is read as `_json.test`.",
            id="a-field-in-the-record",
        ),
        pytest.param(
            "_nope",
            "`_nope` is not a column of this source's table.",
            id="an-underscore-name-is-no-path",
        ),
    ],
)
def test_a_run_naming_an_unknown_field_says_so_and_where_a_field_in_the_record_is_read(
    monkeypatch, name, message, preview_fails
):
    from clickhouse_connect.driver.exceptions import ClickHouseError

    raw = _UNKNOWN_FIELD_ERROR.format(name=name)
    client = _ClickHouse(fail=ClickHouseError(raw), fail_preview=preview_fails)
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result, _client = _run(client=client, registry=_Rules(where=f"{name} = 'test'"))

    [error] = result.sql_errors
    assert error.message == message
    assert (error.clickhouse_code, error.clickhouse_error) == (47, "UNKNOWN_IDENTIFIER")
    assert "DB::Exception" not in error.message
    warnings = " ".join(result.cost_estimate.warnings or [])
    assert "DB::Exception" not in warnings
    assert "for url" not in warnings


def test_a_run_whose_unknown_identifier_has_no_quoted_name_keeps_clickhouses_text(monkeypatch):
    from clickhouse_connect.driver.exceptions import ClickHouseError

    raw = (
        "Received ClickHouse exception, code: 47, server response: Code: 47. DB::Exception: "
        "an identifier went missing. (UNKNOWN_IDENTIFIER) (for url http://127.0.0.1:8123)"
    )
    client = _ClickHouse(fail=ClickHouseError(raw))
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result, _client = _run(client=client)

    [error] = result.sql_errors
    assert error.message.startswith("Code: 47. DB::Exception: an identifier went missing")
    assert error.clickhouse_code is None
    assert "for url" not in error.message


def test_an_on_demand_run_does_not_query_a_rule_the_runner_would_refuse(monkeypatch):
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result, _client = _run(client=client, registry=_Rules(where=""))

    assert result.results == []
    assert result.execution_time_ms == 0
    assert result.sql_errors
    assert client.ran == []


class _UnusedRules:
    def get(self, name: str):
        raise AssertionError(f"an unsaved detection must not load {name}")


def _draft_run(body, **overrides):
    overrides.pop("client", None)
    return _run_rule_request(
        body=body,
        tenant_ids=overrides.pop("tenant_ids", None),
        settings=_settings(),
        registry=overrides.pop("registry", _UnusedRules()),
        sources=overrides.pop("sources", _Sources()),
        schemas=None,
    )


def test_an_unsaved_where_clause_runs_without_a_stored_rule(monkeypatch):
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result = _draft_run(
        RuleV2RunRequest(source="filebeat", rule=RuleV2RunRule(where_clause="severity = 'high'")),
        client=client,
    )

    assert result.sql_errors == []
    assert result.results == [{"severity": "high"}]
    assert any("severity = 'high'" in sql for sql, _kwargs in client.ran)


def test_an_unsaved_match_runs_as_its_compiled_where(monkeypatch):
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result = _draft_run(
        RuleV2RunRequest(
            source="filebeat",
            rule=RuleV2RunRule(match=RuleCondition(field="severity", value="high")),
        ),
        client=client,
    )

    assert result.sql_errors == []
    assert result.results == [{"severity": "high"}]
    assert any("severity" in sql and "high" in sql for sql, _kwargs in client.ran)


def test_an_unsaved_cel_filter_runs_without_being_saved(monkeypatch):
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result = _draft_run(
        RuleV2RunRequest(
            source="filebeat", rule=RuleV2RunRule(cel_filter='severity == "critical"')
        ),
        client=client,
    )

    assert result.sql_errors == []
    assert result.results == [{"severity": "high"}]
    assert client.ran


def test_a_named_rule_runs_without_a_detection_in_the_body(monkeypatch):
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result = _draft_run(
        RuleV2RunRequest(source="filebeat", rule=RuleV2RunRule(name="high")),
        client=client,
        registry=_Rules(),
    )

    assert result.sql_errors == []
    assert any("severity = 'high'" in sql for sql, _kwargs in client.ran)


def test_an_unsaved_user_sql_runs_without_a_stored_rule(monkeypatch):
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result = _draft_run(
        RuleV2RunRequest(
            source="filebeat",
            rule=RuleV2RunRule(user_sql="SELECT severity FROM {{source}} WHERE severity = 'high'"),
        ),
        client=client,
    )

    assert result.sql_errors == []
    assert any("severity = 'high'" in sql for sql, _kwargs in client.ran)


def test_a_where_run_ignores_source_type(monkeypatch):
    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda self: client)

    result = _draft_run(
        RuleV2RunRequest(
            source="filebeat",
            rule=RuleV2RunRule(where_clause="severity = 'high'", source_type="hyperdx"),
        ),
        client=client,
    )

    assert result.sql_errors == []
    assert result.results == [{"severity": "high"}]
    RuleV2RunRequest(source="filebeat", rule=RuleV2RunRule(name="high", source_type=None))


def test_a_run_needs_a_name_or_one_detection():
    with pytest.raises(ValidationError, match="give 'name'"):
        RuleV2RunRequest(source="filebeat", rule=RuleV2RunRule())
    with pytest.raises(ValidationError, match="not both"):
        RuleV2RunRequest(
            source="filebeat",
            rule=RuleV2RunRule(name="high", where_clause="severity = 'high'"),
        )
    with pytest.raises(ValidationError, match="one of them"):
        RuleV2RunRequest(
            source="filebeat",
            rule=RuleV2RunRule(
                where_clause="severity = 'high'",
                match=RuleCondition(field="severity", value="high"),
            ),
        )


def test_an_on_demand_run_reports_a_missing_source():
    with pytest.raises(ProblemError) as raised:
        _run_stored_rule(
            name="high",
            source_name="missing",
            cost_window_minutes=None,
            tenant_ids=None,
            settings=_settings(),
            registry=_Rules(),
            sources=_Sources(),
            schemas=None,
        )

    assert raised.value.status == 404


@pytest.mark.parametrize(
    ("permissions", "status"),
    [
        pytest.param(None, 401, id="no-credentials"),
        pytest.param(["rule:read"], 403, id="no-rule-validate"),
        pytest.param(["rule:validate"], 403, id="no-schema-read"),
        # Past both checks, the run looks the source up and finds none.
        pytest.param(["rule:validate", "schema:read"], 404, id="both"),
    ],
)
def test_a_run_returns_rows_so_it_needs_schema_read_as_well(
    client, app, api_settings, permissions, status
):
    from tests.support.held_callers import caller_in_group, define_role

    body = {"source": "no-such-source", "rule": {"where_clause": "severity = 'high'"}}
    if permissions is None:
        response = client.post("/api/v1/rules-v2/run", json=body)
    else:
        define_role(app, "run_probe", permissions, scoped=False)
        caller = caller_in_group(app, api_settings, "probe", roles=["run_probe"], org_ids=[])
        response = caller.post("/api/v1/rules-v2/run", json=body)

    assert response.status_code == status, response.text


class _AnySources:
    def __init__(self, *tests: SourceMatch):
        self.tests = list(tests)

    def get_source(self, name: str):
        return Source(  # ty: ignore[pydantic-discarded-extra-argument]
            source=name,
            match=SourceMatch(any=self.tests),
            transform=SourceTransform(engine="vector"),
        )


@pytest.mark.parametrize(
    ("value", "quoted"),
    [
        pytest.param("y", "'y'", id="plain"),
        pytest.param("{match_value_0:String}", "'{match_value_0:String}'", id="placeholder"),
    ],
)
def test_a_run_over_an_any_match_reads_only_the_sources_rows(monkeypatch, value, quoted):
    sources = _AnySources(
        SourceMatch(field="f", value=value),
        SourceMatch(field="g", value="z", operator="includes"),
    )

    client = _ClickHouse()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda _self: client)

    answer, _client = _run(client=client, sources=sources)

    assert answer.sql_errors == []
    for sql, _kwargs in client.ran:
        assert f"toString(_json.`f`) = {quoted}" in sql
        assert "position(toString(_json.`g`), 'z') > 0" in sql
        assert " OR " in sql


def test_a_run_over_another_orgs_fetcher_source_is_refused(client, app, admin_headers, monkeypatch):
    from dfe_engine.api.deps import get_source_registry

    source = Source.model_validate(
        {
            "source": "theirs",
            "current": "1.0.0",
            "versions": {
                "1.0.0": {
                    "date_time": "2026-01-01",
                    "fetcher": {"source_type": "aws", "org": "org-a", "config": {}},
                }
            },
        }
    )
    registry = SimpleNamespace(get_source=lambda _name: source)
    app.dependency_overrides[get_source_registry] = lambda: registry
    monkeypatch.setattr(
        "dfe_engine.api.v1.sources.held_org_names", lambda *_args, **_kwargs: {"org-b"}
    )
    monkeypatch.setattr(rulesV2, "_row_read_tenant_ids", lambda *_args: ["t-b"])
    body = {"source": "theirs", "rule": {"where_clause": "severity = 'high'"}}

    response = client.post("/api/v1/rules-v2/run", json=body, headers=admin_headers)

    assert response.status_code == 403, response.text
    assert response.json()["code"] == "org_not_granted"
    assert "org-a" not in response.text
