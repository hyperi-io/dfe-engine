#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_plain_sql.py
#  Purpose:      Compiled Sigma conditions find exactly the events pySigma's matcher does
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Each kind of Sigma test, compiled and run on a real ClickHouse beside pySigma."""

import json
import subprocess

import pytest
from sigma.exceptions import SigmaError
from sigma.rule import SigmaRule

from dfe_engine.clickhouse.quoting import quote_identifier, quote_literal
from dfe_engine.sigma.batch_sql import write_batches
from dfe_engine.sigma.condition import bind, rule_condition
from dfe_engine.sigma.nodes import AnyOf, Constant, Not, Text
from dfe_engine.sigma.plain_sql import Column, write_condition
from tests.support.clickhouse_local import clickhouse_local
from tests.support.sigma_proof import RAW, cases, one_query_each, score

SELECTIONS = {
    "plain": {"Command": "whoami"},
    "plain, not ascii": {"Command": "ÉCOLE"},
    "ends with, special characters": {"Image|endswith": "\\cmd_100%.exe"},
    "starts with": {"Image|startswith": "C:\\Temp\\"},
    "contains, not ascii": {"Command|contains": "ˢave é"},
    "contains a quote": {"Command|contains": "it's \\' here"},
    "wildcards inside": {"Path": "C:\\*\\x?.exe"},
    "anything": {"Path": "*"},
    "empty": {"Path": ""},
    "not empty": {"Path|neq": ""},
    "one of a list": {"Image|endswith": ["\\a_b.exe", "\\c.exe"]},
    "all of a list": {"Command|contains|all": ["-enc", "-nop"]},
    "case kept": {"Command|cased": "Whoami"},
    "case kept, part": {"Command|contains|cased": "Who_ami"},
    "number": {"Port": 443},
    "fraction": {"Score": 0.5},
    "more than": {"Size|gt": 10},
    "at most": {"Size|lte": 5},
    "not equal": {"Size|neq": 5},
    "true": {"Signed": True},
    "present": {"Signed|exists": True},
    "absent": {"Signed|exists": False},
    "null": {"User": None},
    "v4 range": {"Address|cidr": "10.0.0.0/8"},
    "v6 range": {"Address|cidr": "fd00::/8"},
    "any v6 address": {"Address|cidr": "::/0"},
    "regex": {"Command|re": r"^cmd\.exe\s+/c"},
    "regex, dot and line break": {"Command|re": "a.b"},
    "regex, case ignored": {"Command|re|i": "WHOAMI$"},
    "expansion": {"Payload|base64offset|contains": "IEX"},
    "another field": {"Source|fieldref": "Target"},
    "ends with another field": {"Source|fieldref|endswith": "Target"},
    "keywords": ["wevtutil", "clear*log"],
}


class EveryField(dict):
    """A source that has every field, each in a column of its name."""

    def __missing__(self, name):
        return Column(quote_identifier(RAW if name is None else name))


def _rule(selection, condition="selection"):
    detection = {"selection": selection, "condition": condition}
    if "other" in condition:
        detection["other"] = {"Other": "x"}
    logsource = {"category": "process_creation"}
    return SigmaRule.from_dict({"title": "t", "logsource": logsource, "detection": detection})


def _ask(expressions, declared="s Nullable(String)", row="NULL"):
    """Return what ClickHouse makes of each expression over one row."""
    query = f"SELECT {', '.join(expressions)} FROM VALUES('{declared}', ({row}))"
    done = subprocess.run(
        [*clickhouse_local(), "--format=JSONCompactEachRow", "--query", query],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return json.loads(done.stdout)


@pytest.fixture(scope="module")
def scored(tmp_path_factory):
    """Score every selection, by itself and negated, in one ClickHouse run."""
    rules = {
        (name, condition): _rule(selection, condition)
        for name, selection in SELECTIONS.items()
        for condition in ("selection", "other and not selection")
    }
    judged = [cases(rule) for rule in rules.values()]
    trees = [rule_condition(rule) for rule in rules.values()]
    done = write_batches(
        {str(n): tree for n, tree in enumerate(trees)},
        EveryField(),
        events="events",
        keep=("_rule", "_case"),
        most_bytes=4 * 1024,
    )
    count = len(done.queries)
    assert (count > 1, done.refused) == (True, {})
    queries = {
        "alone": one_query_each([write_condition(tree, EveryField()) for tree in trees]),
        "in batches": [([int(key) for key in b.rules], b.sql) for b in done.queries],
    }
    store = tmp_path_factory.mktemp("plain")
    return {
        (form, *rule): result
        for form, asked in queries.items()
        for rule, result in zip(
            rules, score(judged, asked, clickhouse_local(), store / form), strict=True
        )
    }


@pytest.mark.parametrize("form", ["alone", "in batches"])
@pytest.mark.parametrize("condition", ["selection", "other and not selection"])
@pytest.mark.parametrize("name", SELECTIONS)
def test_finds_what_the_matcher_finds(scored, form, name, condition):
    result = scored[form, name, condition]
    assert (result.missed, result.false, result.error, result.exercised) == ([], [], None, True)


def test_a_list_passes_on_any_one_value():
    columns: dict[str | None, Column] = {"Args": Column("a", many=True)}
    detections = [
        {"Args|contains": "-ENC"},
        {"Args": "-e"},
        {"Args": None},
        {"Args|cidr": "10.0.0.0/8"},
        {"Args": ""},
    ]
    asked = [write_condition(rule_condition(_rule(d)), columns) for d in detections]
    declared = "a Array(Nullable(String))"
    assert _ask(asked, declared, "['cmd', '-enc', NULL, '10.1.2.3']") == [1, 0, 0, 1, 0]
    assert _ask(asked, declared, "['cmd', '']") == [0, 0, 0, 0, 1]
    assert _ask(asked, declared, "[]") == [0, 0, 1, 0, 1]


@pytest.mark.parametrize(
    "value", ["", "-", "not an address", "1e999", "10.0.0.0/8", "\\", "é\\xff"]
)
def test_no_value_makes_a_test_throw(value):
    columns = EveryField({name: Column("s") for name in ("Address", "Size", "Port", "Command")})
    names = ["v4 range", "v6 range", "more than", "at most", "not equal", "number", "regex"]
    asked = [write_condition(rule_condition(_rule(SELECTIONS[n])), columns) for n in names]
    assert set(_ask(asked, row=quote_literal(value))) <= {0, 1}


@pytest.mark.parametrize(
    ("network", "inside"),
    [
        ("::/0", "2001:db8::1"),
        ("::ffff:0:0/96", "::ffff:10.1.2.3"),
        ("::ffff:a00:0/104", "::ffff:10.1.2.3"),
    ],
)
def test_an_ipv4_address_is_in_no_ipv6_range(network, inside):
    columns: dict[str | None, Column] = {"Address": Column("s")}
    asked = [write_condition(rule_condition(_rule({"Address|cidr": network})), columns)]
    assert _ask(asked, row="'10.1.2.3'") == [0]
    assert _ask(asked, row=quote_literal(inside)) == [1]


def test_a_list_is_compared_with_a_column_of_any_name():
    columns: dict[str | None, Column] = {"Args": Column("a", many=True), "x": Column("x")}
    asked = [write_condition(rule_condition(_rule({"Args|fieldref": "x"})), columns)]
    assert _ask(asked, "a Array(String), x String", "['one'], 'two'") == [0]


def test_a_v4_range_finds_an_address_an_ipv6_column_holds():
    columns: dict[str | None, Column] = {"Address": Column("toString(a)")}
    asked = [write_condition(rule_condition(_rule(SELECTIONS["v4 range"])), columns)]
    assert _ask(asked, "a Nullable(IPv6)", "'10.1.2.3'") == [1]
    assert _ask(asked, "a Nullable(IPv6)", "'11.1.2.3'") == [0]


@pytest.mark.parametrize(
    ("condition", "fields", "left", "missing", "widened"),
    [
        ("selection", {"A", "B"}, "whole", set(), set()),
        ("selection", {"A"}, Text("A", ("1",)), {"B"}, set()),
        ("selection", set(), Constant(False), {"A", "B"}, set()),
        ("not selection", set(), Constant(True), {"A", "B"}, {"A", "B"}),
        ("not selection", {"B"}, Not(Text("B", ("2",))), {"A"}, {"A"}),
    ],
)
def test_a_field_the_source_lacks_is_settled(condition, fields, left, missing, widened):
    tree = rule_condition(_rule([{"A": "1"}, {"B": "2"}], condition))
    bound = bind(tree, fields)
    assert bound.condition == (tree if left == "whole" else left)
    assert (bound.missing, bound.widened) == (missing, widened)


@pytest.mark.parametrize(("condition", "widened"), [("selection", {"A"}), ("not selection", set())])
def test_a_null_test_on_a_field_the_source_lacks_widens_a_rule(condition, widened):
    bound = bind(rule_condition(_rule({"A": None}, condition)), {"B"})
    assert (bound.missing, bound.widened) == ({"A"}, widened)


@pytest.mark.parametrize("condition", ["selection", "not selection"])
def test_a_field_the_source_lacks_is_not_taken_for_empty(condition):
    bound = bind(rule_condition(_rule({"A": ""}, condition)), {"B"})
    assert bound.condition == Constant(condition != "selection")
    assert bound.missing == {"A"}


@pytest.mark.parametrize(
    ("condition", "widened"),
    [
        ("(gone and other) or kept", set()),
        ("not (kept or not gone) or kept", {"A"}),
        ("not (gone and other) and kept", {"B"}),
        ("(gone and kept) or kept", {"A"}),
    ],
)
def test_only_a_branch_that_is_left_widens_a_rule(condition, widened):
    detection = {"gone": {"A": None}, "other": {"B": "x"}, "kept": {"C": "y"}}
    rule = SigmaRule.from_dict(
        {
            "title": "t",
            "logsource": {"product": "windows"},
            "detection": detection | {"condition": condition},
        }
    )
    assert bind(rule_condition(rule), {"C"}).widened == widened


def test_a_source_with_no_event_text_is_blind_to_keywords():
    bound = bind(rule_condition(_rule(["wevtutil"])), {"A"})
    assert (bound.condition, bound.missing) == (Constant(False), {"the event's text"})


def test_two_conditions_match_on_either():
    detection = {"a": {"A": "1"}, "b": {"B": "2"}, "condition": ["a", "b"]}
    rule = SigmaRule.from_dict(
        {"title": "t", "logsource": {"product": "windows"}, "detection": detection}
    )
    assert rule_condition(rule) == AnyOf((Text("A", ("1",)), Text("B", ("2",))))


@pytest.mark.parametrize(
    "selection",
    [
        pytest.param({"Time|minute": 5}, id="part_of_a_time"),
        pytest.param({"Time|hour|gte": 22}, id="limit_on_part_of_a_time"),
        pytest.param({"User|expand": "%admins%"}, id="unfilled_placeholder"),
    ],
)
def test_what_a_hunt_cannot_say_is_an_error(selection):
    with pytest.raises(SigmaError):
        rule_condition(_rule(selection))


def test_a_number_as_a_keyword_is_searched_as_its_text():
    assert rule_condition(_rule([4624])) == rule_condition(_rule(["4624"]))
