"""A Sigma rule's fields under a naming standard held as data."""

import pytest
from pydantic import ValidationError
from sigma.rule import SigmaRule

from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.sigma.condition import AllOf, AnyOf, Text, rule_condition
from dfe_engine.sigma.naming import Renames, UnknownMappingError, leave_out_unreadable, renaming_for

LINUX = [
    Renames(fields={"User": "user.name"}),
    Renames(category="process_creation", fields={"Image": ["process.executable", "process.exe"]}),
]
STANDARD = {"windows": ["ecs_windows"], "linux": LINUX, "*": [Renames(fields={"act": "action"})]}


def _rule(product: str | None, detection: dict[str, str], **logsource: str) -> SigmaRule:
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
    assert isinstance(node, Text)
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


@pytest.mark.parametrize(
    ("fields", "tested", "left_out"),
    [
        (
            {"registry_key_name", "action"},
            {"registry_key_name", "action"},
            {"source"},
        ),
        (
            {"registry_key_name"},
            {"registry_key_name"},
            {"Registry.action", "source"},
        ),
    ],
)
def test_a_test_the_mapping_adds_is_kept_when_a_later_step_gives_it_a_field(
    fields, tested, left_out
):
    pipeline = renaming_for(CIM, "windows", standard="ours")
    dropped = leave_out_unreadable(pipeline, fields)
    rule = _rule("windows", {"TargetObject": "x"}, category="registry_delete")
    assert _fields(rule_condition(rule, pipeline)) == tested
    assert dropped == left_out


def test_one_pipeline_leaves_nothing_behind_for_the_next_rule():
    for _ in range(2):
        rule = _rule("windows", {"Image": "x"}, service="sysmon")
        pipeline = renaming_for(STANDARD, "windows", standard="ours")
        assert _fields(rule_condition(rule, pipeline)) == {"process.executable", "winlog.channel"}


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
    ("fields", "tested", "left_out"),
    [
        ({"process.executable", "winlog.channel"}, {"process.executable", "winlog.channel"}, set()),
        ({"process.executable"}, {"process.executable"}, {"winlog.channel"}),
    ],
)
def test_a_log_source_test_on_a_field_the_source_lacks_is_left_out(fields, tested, left_out):
    pipeline = renaming_for(STANDARD, "windows", standard="ours")
    dropped = leave_out_unreadable(pipeline, fields)
    rule = _rule("windows", {"Image": "x"}, service="sysmon")
    assert _fields(rule_condition(rule, pipeline)) == tested
    assert dropped == left_out
