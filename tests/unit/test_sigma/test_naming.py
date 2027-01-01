"""A Sigma rule's fields under a naming standard held as data."""

import pytest
from pydantic import ValidationError
from sigma.rule import SigmaRule

from dfe_engine.fieldmap.models import LogSources, Values
from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.sigma.condition import (
    AllOf,
    AnyOf,
    Empty,
    Missing,
    Not,
    Number,
    SameAs,
    Text,
    rule_condition,
)
from dfe_engine.sigma.naming import (
    Renames,
    UnknownMappingError,
    UnknownValueError,
    log_sources_for,
    marked,
    renaming_for,
    unmarked,
)
from dfe_engine.source.models import LogSource

LINUX = [
    Renames(fields={"User": "user.name"}),
    Renames(category="process_creation", fields={"Image": ["process.executable", "process.exe"]}),
]
STANDARD = {"windows": ["ecs_windows"], "linux": LINUX, "*": [Renames(fields={"act": "action"})]}


def _rule(product: str | None, detection: dict | list, **logsource: str) -> SigmaRule:
    source = logsource | ({"product": product} if product else {}) or {"category": "any"}
    return SigmaRule.from_dict(
        {
            "title": "t",
            "logsource": source,
            "detection": {"selection": detection, "condition": "selection"},
        }
    )


def _fields(node: object) -> set[str | None]:
    if isinstance(node, (AllOf, AnyOf)):
        return set().union(*map(_fields, node.children))
    assert isinstance(node, (Text, Number))
    return {node.field}


@pytest.mark.parametrize(
    ("product", "logsource", "field", "named"),
    [
        ("windows", {"category": "process_creation"}, "Image", {"process.executable"}),
        ("linux", {"category": "network_connection"}, "User", {"user.name"}),
        (
            "linux",
            {"category": "process_creation"},
            "Image",
            {"process.executable", "process.exe"},
        ),
        ("linux", {"category": "file_event"}, "Image", {"Image"}),
        ("aws", {"service": "cloudtrail"}, "act", {"action"}),
        (None, {"category": "proxy"}, "act", {"action"}),
    ],
)
def test_a_rule_reads_the_standards_names(product, logsource, field, named):
    rule = _rule(product, {field: "x"}, **logsource)
    pipeline = renaming_for(STANDARD, product, standard="ours")
    assert _fields(rule_condition(rule, pipeline)) == named


@pytest.mark.parametrize(
    ("category", "field", "named"),
    [
        ("process_creation", "CommandLine", "process"),
        ("process_creation", "ParentImage", "parent_process_path"),
        ("registry_set", "TargetObject", "registry_key_name"),
        ("file_event", "TargetFilename", "file_path"),
        ("network_connection", "DestinationPort", "dest_port"),
    ],
)
def test_the_shipped_cim_names_leave_out_the_dataset(category, field, named):
    shipped = FieldMapRegistry("").get_map("cim")
    rule = _rule("windows", {field: "x"}, category=category)
    assert _fields(
        rule_condition(rule, renaming_for(shipped.sigma, "windows", standard="cim"))
    ) == {named}


CIM = {"windows": ["splunk_windows", "splunk_cim", Renames(prefixes={"Registry.": ""})]}


def _value(name: str, value: str) -> Text:
    return Text(name, (value,))


NEITHER = AllOf((Missing("x"), Missing("y")))
BOTH_EMPTY = AllOf((Empty("x"), Empty("y")))
EITHER_HOLDS = AnyOf((Not(Missing("x")), Not(Missing("y"))))
EITHER_IS_V = AnyOf((_value("x", "v"), _value("y", "v")))


@pytest.mark.parametrize(
    ("detection", "tree"),
    [
        ({"a0": "v"}, EITHER_IS_V),
        ({"a0": None}, NEITHER),
        ({"a0|exists": False}, NEITHER),
        ({"a0|exists": True}, EITHER_HOLDS),
        ({"a0": [None, "v"]}, AnyOf((NEITHER, EITHER_IS_V))),
        ([{"a0": None}, {"c": None}], AnyOf((NEITHER, Missing("c")))),
        ({"a0|neq": "v"}, AllOf((Not(_value("x", "v")), Not(_value("y", "v"))))),
        ({"a0": ""}, BOTH_EMPTY),
        ({"a0": ["", "v"]}, AnyOf((BOTH_EMPTY, EITHER_IS_V))),
        ({"a0|windash": ""}, AllOf((AnyOf((Empty("x"),)), AnyOf((Empty("y"),))))),
        ({"a0|neq": ""}, AnyOf((Not(Empty("x")), Not(Empty("y"))))),
    ],
)
def test_a_field_of_two_names_is_absent_only_where_both_are(detection, tree):
    steps = {"*": [Renames(fields={"a0": ["x", "y"]})]}
    rule = _rule("linux", detection, category="any")
    assert rule_condition(rule, renaming_for(steps, "linux", standard="ours")) == tree


@pytest.mark.parametrize(
    ("has", "detection", "tree"),
    [
        ({"y"}, {"a0": "v"}, _value("y", "v")),
        ({"y"}, {"a0": None}, Missing("y")),
        ({"y"}, {"a0|exists": True}, Not(Missing("y"))),
        ({"x", "y"}, {"a0": "v"}, EITHER_IS_V),
        (set(), {"a0": "v"}, EITHER_IS_V),
    ],
    ids=["one", "one_null", "one_exists", "both", "neither"],
)
def test_a_field_of_two_names_is_tested_under_those_the_source_has(has, detection, tree):
    steps = {"*": [Renames(fields={"a0": ["x", "y"]})]}
    rule = _rule("linux", detection, category="any")
    pipeline = renaming_for(steps, "linux", standard="ours", fields=has)
    assert rule_condition(rule, pipeline) == tree


@pytest.mark.parametrize(
    ("has", "tree"),
    [
        ({"x", "y"}, EITHER_IS_V),
        ({"x"}, _value("x", "v")),
    ],
    ids=["both", "the_later_name"],
)
def test_a_name_a_later_step_renames_is_not_dropped_first(has, tree):
    """``Registry.x`` is no field itself, and becomes ``x`` by the step after."""
    steps = {
        "*": [Renames(fields={"a0": ["Registry.x", "y"]}), Renames(prefixes={"Registry.": ""})]
    }
    rule = _rule("linux", {"a0": "v"}, category="any")
    pipeline = renaming_for(steps, "linux", standard="ours", fields=has)
    assert rule_condition(rule, pipeline) == tree


# The values step follows the rename in the data, and applies before it all the same.
DIRECTION = {
    "*": [
        Renames(fields={"Initiated": "way"}),
        Values(values={"Initiated": {"true": "egress", "false": "ingress", "3": "out*"}}),
    ]
}


@pytest.mark.parametrize(
    ("value", "held"),
    [
        ("true", ("egress",)),
        ("FALSE", ("ingress",)),
        (True, ("egress",)),
        (3, ("out*",)),
    ],
)
def test_a_value_is_written_as_the_events_hold_it(value, held):
    rule = _rule("linux", {"Initiated": value}, category="any")
    pipeline = renaming_for(DIRECTION, "linux", standard="ours")
    assert rule_condition(rule, pipeline) == Text("way", held)


@pytest.mark.parametrize(
    "detection",
    [
        {"Initiated": "maybe"},
        {"Initiated": ["true", "maybe"]},
        {"Initiated|contains": "tru"},
        {"Initiated|re": "true"},
        {"Initiated|fieldref": "other"},
    ],
    ids=["unknown", "one_of_a_list", "wildcard", "regex", "field"],
)
def test_a_value_the_standard_has_no_word_for_is_refused_by_name(detection):
    rule = _rule("linux", detection, category="any")
    with pytest.raises(UnknownValueError, match="ours has no value for Initiated"):
        rule_condition(rule, renaming_for(DIRECTION, "linux", standard="ours"))


@pytest.mark.parametrize(
    ("steps", "detection", "kept"),
    [
        (DIRECTION, {"Initiated": None}, Missing("way")),
        (DIRECTION, {"Initiated|exists": True}, Not(Missing("way"))),
        (DIRECTION, {"Initiated": ""}, Empty("way")),
        (DIRECTION, {"Initiated|neq": ""}, Not(Empty("way"))),
        (DIRECTION, {"Other": "true"}, Text("Other", ("true",))),
        (
            {"*": [Values(category="other", values={"Initiated": {"true": "egress"}})]},
            {"Initiated": "true"},
            Text("Initiated", ("true",)),
        ),
    ],
    ids=["null", "exists", "empty", "not_empty", "another_field", "another_category"],
)
def test_a_values_step_leaves_the_rest_alone(steps, detection, kept):
    rule = _rule("linux", detection, category="any")
    assert rule_condition(rule, renaming_for(steps, "linux", standard="ours")) == kept


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"Initiated": {}},
        {"Initiated": "egress"},
        {"Initiated": {True: "egress"}},
        {"Initiated": {"true": ""}},
    ],
    ids=["nothing", "no_values", "not_a_table", "a_bool", "no_value"],
)
def test_a_values_step_takes_text_for_text_alone(bad):
    with pytest.raises(ValidationError):
        Values(values=bad)


REFUSED = {"*": [Values(refused={"Details": ["DWORD"], "User": ["\\", "authori"], "Gone": [""]})]}


@pytest.mark.parametrize(
    "detection",
    [
        {"Details": "dword (0x00000001)"},
        {"Details|contains": ["x", "DWORD"]},
        {"User|contains": "AUTHORI"},
        {"User|endswith": "\\SYSTEM"},
        {"User|windash|contains": " -authori"},
        {"Gone": "true"},
        {"Gone": 3},
        {"Gone": None},
    ],
)
def test_a_text_the_events_never_hold_is_refused_by_name(detection):
    rule = _rule("linux", detection, category="any")
    field = next(iter(detection)).partition("|")[0]
    with pytest.raises(UnknownValueError, match=f"ours's events don't hold {field}"):
        rule_condition(rule, renaming_for(REFUSED, "linux", standard="ours"))


@pytest.mark.parametrize(
    "detection",
    [{"Details|re": "D.ORD"}, {"User|re": "svc"}, {"Gone|re": "x"}],
)
def test_a_regex_on_a_field_that_loses_values_is_refused_by_name(detection):
    rule = _rule("linux", detection, category="any")
    field = next(iter(detection)).partition("|")[0]
    with pytest.raises(UnknownValueError, match=f"every {field} value, so no regex can test it"):
        rule_condition(rule, renaming_for(REFUSED, "linux", standard="ours"))


@pytest.mark.parametrize(
    "detection",
    [
        {"Details": "(Empty)"},
        # An escaped wildcard is the character itself, with no backslash in it.
        {"User": "a\\*b"},
        {"Details|contains": "powershell"},
        {"User": "root"},
        {"User": None},
        {"Other": "DWORD"},
    ],
)
def test_a_text_the_events_do_hold_is_left_as_written(detection):
    rule = _rule("linux", detection, category="any")
    renamed = rule_condition(rule, renaming_for(REFUSED, "linux", standard="ours"))
    assert renamed == rule_condition(rule)


@pytest.mark.parametrize(
    ("products", "category", "field", "named"),
    [
        (STANDARD, "process_creation", "Image", {"process.executable"}),
        (CIM, "registry_delete", "TargetObject", {"registry_key_name"}),
    ],
)
def test_a_renaming_adds_no_log_source_test_of_its_own(products, category, field, named):
    pipeline = renaming_for(products, "windows", standard="ours")
    rule = _rule("windows", {field: "x"}, category=category, service="sysmon")
    assert _fields(rule_condition(rule, pipeline)) == named


@pytest.mark.parametrize(
    ("steps", "own", "detection", "logsource", "read"),
    [
        pytest.param(
            CIM["windows"],
            ["Image"],
            {"Image": "x"},
            {"category": "process_creation"},
            {("Image", True)},
            id="a_field_check_of_a_package",
        ),
        pytest.param(
            [Renames(prefixes={"Proc": ""})],
            ["Processes.user"],
            {"Processes.user": "x"},
            {"category": "any"},
            {("Processes.user", True)},
            id="a_later_prefix",
        ),
    ],
)
def test_a_field_the_source_maps_itself_is_left_as_it_is(steps, own, detection, logsource, read):
    pipeline = renaming_for({"windows": steps}, "windows", standard="ours", own=own)
    names = _fields(rule_condition(_rule("windows", detection, **logsource), pipeline))
    fields = map(str, names)
    assert {(unmarked(f) or f, unmarked(f) is not None) for f in fields} == read


SOURCES = LogSources(log_sources=[{"category": "process_creation", "where": []}])


@pytest.mark.parametrize(
    ("products", "product", "held"),
    [
        ({"windows": ["ecs_windows", SOURCES]}, "windows", ["process_creation"]),
        ({"*": [SOURCES]}, "linux", ["process_creation"]),
        ({"windows": [SOURCES]}, "linux", []),
        ({"*": [SOURCES], "linux": []}, "linux", []),
        ({"windows": [SOURCES]}, "Windows", ["process_creation"]),
    ],
)
def test_the_log_sources_a_product_takes(products, product, held):
    assert [entry.category for entry in log_sources_for(products, product)] == held


def test_a_log_source_step_renames_nothing():
    rule = _rule("linux", {"User": "x"}, category="process_creation")
    pipeline = renaming_for({"linux": [SOURCES]}, "linux", standard="ours")
    assert _fields(rule_condition(rule, pipeline)) == {"User"}


def test_one_pipeline_leaves_nothing_behind_for_the_next_rule():
    for _ in range(2):
        rule = _rule("windows", {"Image": "x"}, service="sysmon")
        pipeline = renaming_for(STANDARD, "windows", standard="ours")
        assert _fields(rule_condition(rule, pipeline)) == {"process.executable"}


@pytest.mark.parametrize(
    ("products", "says"),
    [
        ({}, "no mapping for Sigma product 'windows'"),
        ({"linux": []}, "no mapping for Sigma product 'windows'"),
        ({"windows": ["no_such_mapping"]}, "'no_such_mapping'"),
    ],
)
def test_a_product_with_no_mapping_is_refused_by_name(products, says):
    with pytest.raises(UnknownMappingError, match=says):
        renaming_for(products, "windows", standard="ours")


def test_a_mapping_name_is_never_opened_as_a_file(tmp_path):
    path = tmp_path / "pipeline.yml"
    path.write_text("name: from a file\npriority: 1\ntransformations: []\n", encoding="utf-8")
    with pytest.raises(UnknownMappingError):
        renaming_for({"windows": [str(path)]}, "windows", standard="ours")


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"fields": {}},
        {"prefixes": {}},
        {"prefixes": {"": "x."}},
        {"fields": {"a": "b"}, "template": "x"},
    ],
)
def test_renames_take_field_names_alone(bad):
    with pytest.raises(ValidationError):
        Renames.model_validate(bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"where": []},
        {"category": "a"},
        {"category": "a", "where": [{}]},
        {"category": "a", "where": [{" ": 1}]},
        {"category": "a", "where": [{"f": []}]},
        {"category": "a", "where": [{"f": 1.5}]},
        {"category": "a", "where": [{"f": {"g": 1}}]},
        {"category": "a", "where": [], "condition": "x"},
    ],
)
def test_a_log_source_entry_takes_field_values_alone(bad):
    with pytest.raises(ValidationError):
        LogSource.model_validate(bad)
    with pytest.raises(ValidationError):
        LogSources.model_validate({"log_sources": [bad]})


def test_a_cased_value_stays_cased_once_written_as_the_events_hold_it():
    rule = _rule("linux", {"Initiated|cased": "true"}, category="any")
    pipeline = renaming_for(DIRECTION, "linux", standard="ours")
    assert rule_condition(rule, pipeline) == Text("way", ("egress",), cased=True)


def test_a_comparison_with_a_field_of_rewritten_values_is_refused():
    rule = _rule("linux", {"Other|fieldref": "Initiated"}, category="any")
    with pytest.raises(UnknownValueError, match="in other words than Other"):
        rule_condition(rule, renaming_for(DIRECTION, "linux", standard="ours"))


def test_a_field_mapped_by_the_source_still_has_its_reference_renamed():
    rule = _rule("linux", {"act|fieldref": "User"}, category="any")
    steps = {"linux": LINUX}
    pipeline = renaming_for(steps, "linux", standard="ours", own=["act"])
    found = rule_condition(rule, pipeline)
    assert found == SameAs(marked("act"), "user.name", "whole", cased=False)
