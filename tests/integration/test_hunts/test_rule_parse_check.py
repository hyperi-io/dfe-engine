# Project:   DFE Engine
# File:      tests/integration/test_hunts/test_rule_parse_check.py
# Purpose:   The rule parse check gets its answer from ClickHouse's own parser
#
# License:   BUSL-1.1
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The rule parse check asks ClickHouse ``EXPLAIN AST`` and never falls back to sqlglot."""

import uuid

import pytest
from clickhouse_connect.driver.exceptions import ClickHouseError

from dfe_engine.clickhouse.errors import unknown_identifier
from dfe_engine.hunts import rule_creation_service
from dfe_engine.hunts.rule_creation_service import RuleCreationService, unknown_field_error

pytestmark = pytest.mark.integration


@pytest.fixture
def no_sqlglot(monkeypatch):
    """Fail the test if the parse check reaches the sqlglot fallback."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("the parse check fell back to sqlglot")

    monkeypatch.setattr(rule_creation_service.sqlglot, "parse", refuse)


@pytest.mark.parametrize("client_fixture", ["ch_client", "manager_client"])
def test_valid_sql_is_parsed_by_clickhouse(request, client_fixture, no_sqlglot):
    service = RuleCreationService(ch_client=request.getfixturevalue(client_fixture))

    errors = service.validate_sql(
        "SELECT * FROM dfe.main WHERE _json.process.name = 'certutil.exe' AND toUInt32(_json.port) > 1024"
    )

    assert errors == []


def test_clickhouse_parses_the_in_call_and_the_rule_is_still_refused(ch_client, no_sqlglot):
    sql = "SELECT * FROM dfe.main WHERE in(_source, dfe.main)"
    ch_client.command(f"EXPLAIN AST {sql}")

    errors = RuleCreationService(ch_client=ch_client).validate_sql(sql)

    assert [error.message for error in errors] == [
        "A rule's SQL may not call in(), which can read a table: "
        "use the IN operator with a list of values"
    ]


def test_a_rule_using_the_in_operator_over_values_is_parsed_and_accepted(ch_client, no_sqlglot):
    errors = RuleCreationService(ch_client=ch_client).validate_sql(
        "SELECT * FROM dfe.main WHERE severity IN ('high', 'critical')"
    )

    assert errors == []


@pytest.mark.parametrize(
    "condition", ["_source IN (SELECT ioc FROM threat.iocs)", "_source IN (threat.iocs)"]
)
def test_clickhouse_parses_a_lookup_and_the_rule_is_still_refused(ch_client, no_sqlglot, condition):
    sql = f"SELECT * FROM dfe.main WHERE {condition}"
    ch_client.command(f"EXPLAIN AST {sql}")

    errors = RuleCreationService(ch_client=ch_client).validate_sql(sql)

    assert len(errors) == 1
    assert errors[0].message.startswith("A rule's condition may not")


@pytest.mark.parametrize("client_fixture", ["ch_client", "manager_client"])
def test_syntax_error_comes_from_clickhouse(request, client_fixture, no_sqlglot):
    service = RuleCreationService(ch_client=request.getfixturevalue(client_fixture))

    sql = "SELECT * FROM dfe.main WHERE host = = 'a'"

    errors = service.validate_sql(sql)

    assert len(errors) == 1
    assert errors[0].message.startswith("ClickHouse could not parse this SQL: Syntax error")
    # The position is the rule's own, not shifted by the EXPLAIN AST prefix.
    assert errors[0].position == sql.index("= 'a'")
    assert f"failed at position {sql.index("= 'a'") + 1}" in errors[0].message


@pytest.fixture
def events_table(ch_client):
    """A source table with a JSON column and one scalar column, dropped afterwards."""
    database = f"dfe_rule_plan_{uuid.uuid4().hex[:8]}"
    ch_client.command(f"CREATE DATABASE `{database}`")
    ch_client.command(
        f"CREATE TABLE `{database}`.`events` (host String, _json JSON) ENGINE = MergeTree ORDER BY host"
    )
    yield database
    ch_client.command(f"DROP DATABASE IF EXISTS `{database}` SYNC")


@pytest.mark.parametrize(
    ("condition", "refused"),
    [
        ("host = 'a'", False),
        ("toString(_json.not.a.real.path) = 'alice'", False),
        ("lower(host, host) = 'x'", True),
    ],
    ids=["known_column", "json_path_is_not_checked", "bad_function_call"],
)
def test_a_condition_clickhouse_cannot_plan_is_refused(
    ch_client, no_sqlglot, events_table, condition, refused
):
    errors = RuleCreationService(ch_client=ch_client).validate_sql(
        f"SELECT * FROM {events_table}.events WHERE {condition}"
    )

    assert bool(errors) is refused, errors
    if refused:
        assert errors[0].message.startswith(
            f"ClickHouse cannot plan this rule against {events_table}.events"
        )
        assert "for url" not in errors[0].message


def test_a_run_naming_an_unknown_column_fails_with_a_name_the_mapping_reads(
    ch_client, events_table
):
    sql = f"SELECT * FROM `{events_table}`.`events` WHERE (test = 'test') LIMIT 1"

    with pytest.raises(ClickHouseError) as raised:
        ch_client.query(sql)

    assert unknown_identifier(raised.value) == "test"
    error = unknown_field_error(raised.value)
    assert error is not None
    assert error.message.startswith("`test` is not a column")


@pytest.mark.parametrize(
    ("field", "message"),
    [
        (
            "NotARealColumn",
            "`NotARealColumn` is not a column of this source's table. "
            "A field that isn't promoted to a column is read as `_json.NotARealColumn`.",
        ),
        ("_not_a_column", "`_not_a_column` is not a column of this source's table."),
    ],
    ids=["a-field-in-the-record", "an-underscore-name"],
)
def test_an_unknown_field_is_named_and_the_error_is_clickhouses_own(
    ch_client, no_sqlglot, events_table, field, message
):
    errors = RuleCreationService(ch_client=ch_client).validate_sql(
        f"SELECT * FROM {events_table}.events WHERE {field} = 'x'"
    )

    [error] = errors
    assert error.message == message
    assert (error.clickhouse_code, error.clickhouse_error) == (47, "UNKNOWN_IDENTIFIER")
