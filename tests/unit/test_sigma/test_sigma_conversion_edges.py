#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_sigma_conversion_edges.py
#  Purpose:      Edge-case Sigma detections through the live conversion path
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What propagation makes of a rule, for one source's Sigma view.

Every case goes through ``propagation.convert_detection_to_where``, the path that
turns a selected catalogue rule into a DFE rule.
"""

import pytest
from sigma.exceptions import SigmaError, SigmaLevelError, SigmaLogsourceError

from dfe_engine.clickhouse.function_guard import refuse_calls_outside_the_row
from dfe_engine.sigma.convert import NoReadableFieldError, convert_detection_to_where
from dfe_engine.sigma.rule_fields import RuleFields, text_column


def _rule(selection: dict, condition: str = "selection", **detection) -> dict:
    return {
        "title": "Edge Case",
        "logsource": {"product": "windows"},
        "detection": {"selection": selection, **detection, "condition": condition},
        "level": "medium",
    }


def _source(*columns: str, **types: str) -> RuleFields:
    """A source whose columns carry the rules' names."""
    table = dict.fromkeys(columns, "Nullable(String)") | types
    return RuleFields(table, standard="sigma", steps={"*": []}, mapped={}, own={})


@pytest.mark.parametrize(
    ("ch_type", "text", "many"),
    [
        ("String", "`f`", False),
        ("LowCardinality(Nullable(String))", "`f`", False),
        ("Nullable(UInt32)", "toString(`f`)", False),
        ("DateTime64(3)", "toString(`f`)", False),
        (
            "Nullable(IPv6)",
            "if(isIPv4String(substring(toString(`f`), 8)), substring(toString(`f`), 8), "
            "toString(`f`))",
            False,
        ),
        ("Array(String)", "`f`", True),
        ("Array(LowCardinality(String))", "`f`", True),
        ("Array(UInt16)", "arrayMap(v -> toString(v), `f`)", True),
    ],
)
def test_each_column_type_reads_as_text(ch_type, text, many):
    column = text_column("f", ch_type)

    assert (column.text, column.many) == (text, many)


def test_any_field_name_is_quoted():
    name = "a`b\\c d"

    where = convert_detection_to_where(_rule({name: "v"}), _source(name)).where

    assert where == "ifNull(lower(`a``b\\\\c d`) = 'v', 0)"


def test_a_thousand_conditions_join_into_one_conjunction():
    names = [f"field{i}" for i in range(1000)]

    where = convert_detection_to_where(_rule(dict.fromkeys(names, "v")), _source(*names)).where

    assert (where[0], where[-1]) == ("(", ")")
    assert sorted(where[1:-1].split(" AND ")) == sorted(
        f"ifNull(lower(`{n}`) = 'v', 0)" for n in names
    )


def test_a_condition_calls_nothing_a_hunt_may_not():
    selection = {
        "a|contains": "é",
        "b|re": "x.*",
        "c|cidr": "10.0.0.0/8",
        "d|gt": 4,
        "e": None,
        "f|fieldref": "a",
        "many": "v",
    }
    source = _source(*"abcdef", many="Array(IPv6)")

    converted = convert_detection_to_where(_rule(selection), source)

    assert converted.missing == []
    refuse_calls_outside_the_row(converted.where, subject="A rule's detection condition")


def test_a_field_the_source_lacks_is_reported_and_reads_as_absent():
    rule = _rule({"Image": ["a.exe", "b.exe"]}, "selection or other", other={"User": "x"})

    converted = convert_detection_to_where(rule, _source("Image"))

    assert converted.missing == ["User"]
    assert "User" not in converted.where


@pytest.mark.parametrize("unless", [{"User": "x"}, ["wevtutil"]], ids=["field", "keyword"])
def test_a_rule_that_would_match_more_without_a_field_is_refused(unless):
    rule = _rule({"Image": "a.exe"}, "selection and not filter", filter=unless)

    with pytest.raises(NoReadableFieldError, match="leaves events out by"):
        convert_detection_to_where(rule, _source("Image"))


def test_a_condition_longer_than_a_hunt_can_run_is_refused():
    rule = _rule({"Image": [f"{n:0>60}" for n in range(4000)]})

    with pytest.raises(ValueError, match="a hunt can run"):
        convert_detection_to_where(rule, _source("Image"))


@pytest.mark.parametrize(
    "condition", ["selection", "not selection"], ids=["matches-nothing", "matches-everything"]
)
def test_a_rule_left_with_no_test_is_refused(condition):
    with pytest.raises(NoReadableFieldError, match="no field for User"):
        convert_detection_to_where(_rule({"User": "x"}, condition), _source("Image"))


def test_a_rule_without_a_logsource_is_refused():
    rule = {"title": "t", "detection": {"s": {"f": "v"}, "condition": "s"}}

    with pytest.raises(SigmaLogsourceError, match="must have a log source"):
        convert_detection_to_where(rule, _source("f"))


def test_an_unknown_level_is_refused():
    with pytest.raises(SigmaLevelError, match="not a valid Sigma rule level"):
        convert_detection_to_where(_rule({"f": "v"}) | {"level": "invalid_level"}, _source("f"))


def test_a_correlation_rule_is_refused():
    rule = {
        "title": "Many failures",
        "correlation": {
            "type": "event_count",
            "rules": ["failed_logon"],
            "group-by": ["User"],
            "timespan": "10m",
            "condition": {"gte": 5},
        },
    }

    with pytest.raises(SigmaError):
        convert_detection_to_where(rule, _source("User"))
