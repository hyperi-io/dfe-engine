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

from dfe_engine.clickhouse.errors import parse_code, unknown_identifier
from dfe_engine.clickhouse.function_guard import tokenize
from dfe_engine.hunts import rule_creation_service
from dfe_engine.hunts.hunt_output import matching_rows
from dfe_engine.hunts.rule_creation_service import RuleCreationService, unknown_field_error
from dfe_engine.hunts.rule_guard import refuse_rule_condition
from dfe_engine.hunts.where_text import WhereText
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
        f"CREATE TABLE `{database}`.`events` (_org_id String, host String, _json JSON) ENGINE = MergeTree ORDER BY host"
    )
    yield database
    ch_client.command(f"DROP DATABASE IF EXISTS `{database}` SYNC")


_PLAN = "ClickHouse cannot plan this rule against"
_PATTERN = "ClickHouse cannot compile a pattern in this rule"


@pytest.mark.parametrize(
    ("condition", "refusal"),
    [
        pytest.param("host = 'a'", None, id="known_column"),
        pytest.param("toString(_json.not.a.real.path) = 'alice'", None, id="json_path"),
        pytest.param(r"match(host, 'cmd\\.exe \\(')", None, id="escaped_pattern"),
        pytest.param("host REGEXP 'a|b'", None, id="regexp_operator"),
        pytest.param("match(host, '(' || 'a)')", None, id="concatenated_pattern"),
        pytest.param("lower(host, host) = 'x'", _PLAN, id="bad_function_call"),
        pytest.param("countMatches(host, '(') > 0", _PLAN, id="bad_pattern_the_plan_reads"),
        pytest.param("match(host, '(')", _PATTERN, id="bad_match_pattern"),
        pytest.param("match(concat(host, 'a'), '[')", _PATTERN, id="bad_pattern_after_a_call"),
        pytest.param("host REGEXP '('", _PATTERN, id="bad_regexp_pattern"),
        pytest.param("arrayExists(x -> match(x, '('), [host])", _PATTERN, id="bad_nested_match"),
    ],
)
def test_a_condition_clickhouse_cannot_run_is_refused(
    ch_client, no_sqlglot, events_table, condition, refusal
):
    service = RuleCreationService(ch_client=ch_client)

    saved = service.validate_sql(f"SELECT * FROM {events_table}.events WHERE {condition}")
    stored = service.check_stored(events_table, "events", condition)

    for errors in (saved, stored):
        assert bool(errors) is (refusal is not None), errors
        if refusal:
            assert errors[0].message.startswith(refusal), errors[0].message
            assert "for url" not in errors[0].message


@pytest.fixture
def indexed_table(ch_client, events_table):
    """``indexed``, with a row and each type of skip index a source's table carries."""
    ch_client.command(
        f"CREATE TABLE `{events_table}`.`indexed` (host String, port UInt32, kind String, "
        "msg String, _org_id String, _json JSON, "
        "INDEX host_bloom host TYPE bloom_filter GRANULARITY 1, "
        "INDEX port_minmax port TYPE minmax GRANULARITY 1, "
        "INDEX kind_set kind TYPE set(0) GRANULARITY 1, "
        "INDEX msg_text msg TYPE text(tokenizer = 'splitByNonAlpha') GRANULARITY 1"
        ") ENGINE = MergeTree ORDER BY tuple()"
    )
    ch_client.command(
        f"INSERT INTO `{events_table}`.`indexed` (host, port, kind, msg, _json) "
        "VALUES ('a', 1, 'k', 'a message', '{\"a\": 1}')"
    )
    return f"{events_table}.indexed"


def _plan_codes(ch_client, table, condition) -> tuple[int | None, int | None]:
    """ClickHouse's error code for a plan with every index, and for one without skip indexes."""
    codes = []
    for settings in ({}, rule_creation_service._PLAN_SETTINGS):
        try:
            ch_client.command(
                f"EXPLAIN PLAN SELECT 1 FROM {table} WHERE {condition}", settings=settings
            )
        except ClickHouseError as exc:
            codes.append(parse_code(exc))
        else:
            codes.append(None)
    return codes[0], codes[1]


# Mistakes an index could be the first to notice: a value its type can't hold, a pattern it can't
# read, a token it would split.
_MISTAKES = r"""
hasAllTokens(msg, [1])
hasAnyTokens(msg, 'a b')
hasAnyTokens(msg, ['a b'])
hasToken(msg, '')
hasToken(msg, 'a b')
hasToken(msg, 1)
hasToken(host, 'a b')
hasPhrase(msg, 1)
kind IN (toUInt8(300))
kind IN (1, 2)
kind IN (1, tuple(2))
port IN ('x')
port IN (1, 'a')
port = '1'
port = -1
port = 1.5
port > 'x'
port BETWEEN 'a' AND 'b'
match(msg, '(')
match(host, '[')
msg LIKE 'a\\'
host LIKE 'a\\'
startsWith(msg, 1)
multiSearchAny(host, ['a', 1])
host = toFixedString('a', 1)
host = [1]
host IN (['a'])
host IN (NULL)
host = NULL
has([1], host)
has(['a'], port)
mapContains(host, 'a')
host.a = 1
_json.a > 'x'
toDate('2026-13-45') = today()
toUInt8('x') = port
port / 0 = 1
intDiv(1, 0) = port
throwIf(1) = port
length(port) = 1
host + 1 = 2
isIPAddressInRange(host, 'bad')
toIPv4('bad') = host
cast(host AS NoType) = 1
sum(port) = 1
arrayExists(x -> x = 1, [host])
(host, port) IN (('a', 'b'))
(host, port) = ('a', 'b')
host = 'a' OR port = 'b'
NOT host
extractAll(msg, '(') = []
""".split("\n")


def test_no_mistake_a_full_plan_sees_gets_past_the_rule_check(ch_client, indexed_table):
    codes = {
        condition: _plan_codes(ch_client, indexed_table, condition)
        for condition in _MISTAKES
        if condition
    }
    service = RuleCreationService(ch_client=ch_client)

    missed = {
        condition: pair
        for condition, pair in codes.items()
        if pair[0] != pair[1] and service._pattern_error(WhereText(condition)) is None
    }

    assert missed == {}
    assert len({pair[0] for pair in codes.values()}) > 5


@pytest.mark.parametrize(
    ("condition", "code"),
    [
        pytest.param("host = 'a' AND port > 1 AND hasToken(msg, 'message')", None, id="valid"),
        pytest.param("nope = 1", 47, id="unknown_column"),
        pytest.param("host = 'a' AND nope.b = 1", 47, id="unknown_column_beside_an_index"),
        pytest.param("host = 1", 386, id="string_against_number"),
        pytest.param("port = 'a'", 53, id="number_against_text"),
        pytest.param("lower(port) = 'a'", 43, id="wrong_argument_type"),
        pytest.param("lower(host, host) = 'x'", 42, id="wrong_argument_count"),
        pytest.param("noSuchFunction(host) = 1", 46, id="unknown_function"),
        pytest.param("hasAnyTokens(port, ['a'])", 43, id="text_search_on_a_number"),
        pytest.param("host", 59, id="not_a_condition"),
    ],
)
def test_a_plan_without_skip_indexes_refuses_what_a_full_plan_does(
    ch_client, no_sqlglot, indexed_table, condition, code
):
    codes = _plan_codes(ch_client, indexed_table, condition)

    errors = RuleCreationService(ch_client=ch_client).validate_sql(
        f"SELECT * FROM {indexed_table} WHERE {condition}"
    )

    assert codes == (code, code)
    assert bool(errors) is (code in rule_creation_service._SQL_REFUSALS), errors


def test_the_plan_check_leaves_skip_indexes_out(ch_client, indexed_table):
    sent = []

    class Recording:
        def command(self, cmd, *args, settings=None, **kwargs):
            sent.append((cmd, settings))
            return ch_client.command(cmd, *args, settings=settings, **kwargs)

        def query(self, query, *args, **kwargs):
            return ch_client.query(query, *args, **kwargs)

    RuleCreationService(ch_client=Recording()).validate_sql(
        f"SELECT * FROM {indexed_table} WHERE host = 'a'"
    )

    [(plan, settings)] = [one for one in sent if one[0].startswith("EXPLAIN PLAN")]
    with_indexes = plan.replace("EXPLAIN PLAN", "EXPLAIN PLAN indexes = 1", 1)
    assert "host_bloom" in str(ch_client.command(with_indexes))
    assert "host_bloom" not in str(ch_client.command(with_indexes, settings=settings))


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
    matched = matching_rows(database, "main", ["_org_id"], where, "1", tenant_ids=["own"])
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
