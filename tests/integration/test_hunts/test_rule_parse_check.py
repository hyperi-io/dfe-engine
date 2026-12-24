# Project:   DFE Engine
# File:      tests/integration/test_hunts/test_rule_parse_check.py
# Purpose:   The rule parse check gets its answer from ClickHouse's own parser
#
# License:   BUSL-1.1
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The rule parse check asks ClickHouse ``EXPLAIN AST`` and never falls back to sqlglot.

The caller-SQL guard is held to ClickHouse here too: a condition it accepts has the
same brackets there, and reads one table and one org.
"""

import re
import uuid

import pytest
from clickhouse_connect.driver.exceptions import ClickHouseError
from sqlglot.tokens import TokenType

from dfe_engine.clickhouse.errors import unknown_identifier
from dfe_engine.clickhouse.function_guard import tokenize
from dfe_engine.hunts import rule_creation_service
from dfe_engine.hunts.hunt_output import matching_rows, tenant_condition
from dfe_engine.hunts.rule_creation_service import RuleCreationService, unknown_field_error
from dfe_engine.hunts.rule_guard import refuse_rule_condition
from dfe_engine.sampling.clickhouse_reader import filter_predicate
from tests.support.caller_conditions import ACCEPTED, STATEMENT_WORDS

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


@pytest.fixture
def two_org_table(ch_client):
    """A database whose ``main`` has the same row for two orgs, beside a table ``items``."""
    database = f"dfe_rule_guard_{uuid.uuid4().hex[:8]}"
    words = "".join(f", `{word}` UInt8 DEFAULT 1" for word in STATEMENT_WORDS)
    ch_client.command(f"CREATE DATABASE `{database}`")
    ch_client.command(
        f"CREATE TABLE `{database}`.main (_org_id String, host String, severity String,"
        f" port UInt16, seen DateTime, _json JSON{words}) ENGINE = MergeTree ORDER BY _org_id"
    )
    ch_client.command(
        f"INSERT INTO `{database}`.main (_org_id, host, severity, port, seen, _json) VALUES"
        " ('own', 'own', 'high', 22, now(), '{}'), ('other', 'own', 'high', 22, now(), '{}')"
    )
    ch_client.command(f"CREATE TABLE `{database}`.items (id UInt16) ENGINE = MergeTree ORDER BY id")
    ch_client.command(f"INSERT INTO `{database}`.items VALUES (22)")
    yield database
    ch_client.command(f"DROP DATABASE IF EXISTS `{database}` SYNC")


def _orgs_and_tables(client, database: str, where: str) -> tuple[list[str], list[str]]:
    """The orgs of the rows a hunt held to ``own`` matches, and the tables ClickHouse reads."""
    matched = matching_rows(
        database, "main", ["_org_id"], where, "1", tenant_condition=tenant_condition(["own"])
    )
    orgs = client.query(f"SELECT _org_id FROM {matched}").result_rows
    tree = client.query(f"EXPLAIN QUERY TREE SELECT _org_id FROM {matched}").result_rows
    tables = re.findall(rf"table_name: {database}\.(\w+)", str(tree))
    return [org for (org,) in orgs], tables


def _brackets_clickhouse_reads(client, where: str) -> list[int]:
    """The byte offset of each round bracket ClickHouse's own lexer finds."""
    rows = client.query(
        "SELECT toUInt64(token.1) FROM (SELECT arrayJoin(tokenizeQuery({sql:String})) AS token)"
        " WHERE toString(token.3) LIKE '%RoundBracket'",
        parameters={"sql": where},
    ).result_rows
    return [offset for (offset,) in rows]


# The sampler's parser reads a condition starting with a statement word as a statement.
_NOT_A_FILTER = {"hex literal", "hex literal after IN"} | {
    f"{word} {use}" for word in STATEMENT_WORDS for use in ("as a column", "before IN")
}


# The run's shared server is an older ClickHouse than the one deployed.
@pytest.mark.own_clickhouse
def test_every_accepted_condition_reads_one_table_and_one_org(ch_client, two_org_table):
    lookup = f"port IN (SELECT id FROM {two_org_table}.items)"
    assert _orgs_and_tables(ch_client, two_org_table, lookup) == (["own"], ["main", "items"])

    read, expected = {}, {}
    for name, where in ACCEPTED.items():
        assert refuse_rule_condition(where) is None
        # "accented text" matches neither row.
        expected[name] = ([] if name == "accented text" else ["own"], ["main"])
        read[name] = _orgs_and_tables(ch_client, two_org_table, where)
        if name not in _NOT_A_FILTER:
            as_filter = f"{name}, as a filter"
            rendered = filter_predicate(where)
            assert rendered
            expected[as_filter] = expected[name]
            read[as_filter] = _orgs_and_tables(ch_client, two_org_table, rendered)

        expected[f"{name}, brackets"] = _brackets_clickhouse_reads(ch_client, where)
        read[f"{name}, brackets"] = [
            len(where[: token.start].encode())
            for token in tokenize(where, subject="A rule")
            if token.token_type in (TokenType.L_PAREN, TokenType.R_PAREN)
        ]

    assert read == expected
