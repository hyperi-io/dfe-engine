#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_sigma_proof.py
#  Purpose:      The Sigma proof harness catches each way compiled SQL goes wrong
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Right SQL scores clean and each known mistake is caught, on a real ClickHouse."""

from typing import Any

import pytest
from sigma.rule import SigmaRule

from tests.support.clickhouse_local import clickhouse_local
from tests.support.sigma_proof import Case, cases, one_query_each, score

RULE: dict[str, Any] = {
    "title": "RunDLL32 spawning Explorer",
    "logsource": {"category": "process_creation", "product": "windows"},
    "detection": {
        "selection": {
            "ParentImage|endswith": "\\rundll32.exe",
            "Image|endswith": ["\\explorer.exe", "\\cmd_x.exe"],
        },
        "filter": {"ParentCommandLine|contains": "Control_RunDLL"},
        "condition": "selection and not filter",
    },
}
PARENT = r"lower(ParentImage) LIKE '%\\\\rundll32.exe'"
CHILD = r"(lower(Image) LIKE '%\\\\explorer.exe' OR lower(Image) LIKE '%\\\\cmd\\_x.exe')"
FILTER = r"lower(ParentCommandLine) LIKE '%control\\_rundll%'"
RIGHT = f"{PARENT} AND {CHILD} AND NOT ifNull({FILTER}, 0)"


def _made(detection: dict[str, Any]) -> list[Case]:
    return cases(SigmaRule.from_dict({**RULE, "detection": detection}))


@pytest.fixture(scope="module")
def scored(tmp_path_factory):
    """Score every condition below in one ClickHouse run."""
    conditions = {
        "right": RIGHT,
        "an empty field lost under not": f"{PARENT} AND {CHILD} AND NOT {FILTER}",
        "case kept": RIGHT.replace("lower(ParentImage)", "ParentImage"),
        "one value of a list missing": f"{PARENT} AND lower(Image) LIKE '%explorer.exe'"
        f" AND NOT ifNull({FILTER}, 0)",
        "the filter dropped": f"{PARENT} AND {CHILD}",
        "any text after the name": RIGHT.replace("rundll32.exe'", "rundll32.exe%'"),
        "broken": "no_such_column = 1",
        "none": None,
    }
    made = _made(RULE["detection"])
    scores = score(
        [made] * len(conditions),
        one_query_each(list(conditions.values())),
        clickhouse_local(),
        tmp_path_factory.mktemp("proof") / "store",
    )
    return dict(zip(conditions, scores, strict=True))


def test_right_sql_scores_clean(scored):
    right = scored["right"]
    assert (right.missed, right.false, right.error, right.exercised) == ([], [], None, True)


@pytest.mark.parametrize(
    ("condition", "found", "kind"),
    [
        ("an empty field lost under not", "missed", "unwanted fields missing"),
        ("case kept", "missed", "other case"),
        ("one value of a list missing", "missed", "match"),
        ("the filter dropped", "false", "one test broken"),
        ("any text after the name", "false", "text after"),
    ],
)
def test_a_known_mistake_is_caught(scored, condition, found, kind):
    assert kind in {case.kind for case in getattr(scored[condition], found)}


@pytest.mark.parametrize(
    ("condition", "error"), [("broken", "the query failed"), ("none", "no SQL compiled")]
)
def test_a_rule_with_no_result_is_named(scored, condition, error):
    assert scored[condition].error == error


@pytest.mark.parametrize(
    ("number", "found"),
    [
        pytest.param("_rule + 1", set(), id="right"),
        pytest.param("arrayJoin([_rule + 1, _rule + 1])", {"false"}, id="twice"),
        pytest.param("2 - _rule", {"missed"}, id="another_rule"),
        pytest.param("_rule + 2", {"error"}, id="no_such_rule"),
    ],
)
@pytest.mark.parametrize("quoted", [0, 1], ids=["plain_counts", "quoted_counts"])
def test_a_batch_that_miscounts_is_caught(tmp_path, number, found, quoted):
    made = _made(RULE["detection"])
    batch = f"SELECT {number} AS rule, _rule, _case FROM events WHERE {RIGHT}"
    local = [*clickhouse_local(), f"--output_format_json_quote_64bit_integers={quoted}"]

    scores = score([made] * 2, [([0, 1], batch)], local, tmp_path / "store")

    for each in scores:
        assert {name for name in ("missed", "false", "error") if getattr(each, name)} == found


def test_a_hit_on_a_case_the_rule_has_none_of_is_an_error(tmp_path):
    made = _made(RULE["detection"])
    batch = (
        f"SELECT 1 AS rule, _rule, _case FROM events WHERE {RIGHT} "
        f"UNION ALL SELECT 1, 0, {len(made)}"
    )

    (only,) = score([made], [([0], batch)], clickhouse_local(), tmp_path / "store")

    assert only.error == "the query found a case the rule doesn't have"


@pytest.mark.parametrize(
    "selection",
    [
        pytest.param({"Port": 443}, id="number"),
        pytest.param({"Size|gt": 10}, id="more_than"),
        pytest.param({"Size|lte": 5}, id="at_most"),
        pytest.param({"Signed|exists": True}, id="present"),
        pytest.param({"Address|cidr": "10.0.0.0/8"}, id="address_range"),
        pytest.param({"Command|re": r"^cmd\.exe\s+/c"}, id="regular_expression"),
        pytest.param({"User": None}, id="null"),
        pytest.param({"Path": "C:\\*\\x?.exe"}, id="wildcards_inside"),
        pytest.param({"Payload|base64offset|contains": "IEX"}, id="expansion"),
        pytest.param({"Command|contains|all": ["-enc", "-nop"]}, id="all_of_a_list"),
        pytest.param({"Command|cased": "Whoami"}, id="case_kept"),
        pytest.param({"Source|fieldref": "Target"}, id="another_field"),
        pytest.param(["wevtutil", "clear*log"], id="keywords"),
    ],
)
def test_every_kind_of_test_gets_an_event_each_way(selection):
    verdicts = {case.matches for case in _made({"selection": selection, "condition": "selection"})}
    assert verdicts == {True, False}
