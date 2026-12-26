#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_rule_fields.py
#  Purpose:      A Sigma rule finds its fields on a source's table by any naming standard
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where a rule's fields are read from, and the renaming data the standards ship with."""

import re
from pathlib import Path

import pytest

import dfe_engine.sigma
from dfe_engine.fieldmap.registry import FieldMapRegistry, known_standards
from dfe_engine.sigma.naming import UnknownMappingError
from dfe_engine.sigma.propagation import NoReadableFieldError, convert_detection_to_where
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.source.models import FieldTarget

SHIPPED = FieldMapRegistry("")
JSON = {"_json": "JSON"}


def _fields(table: dict[str, str], standard: str = "ecs", mapped=None, own=None) -> RuleFields:
    found = SHIPPED.get_map(standard)
    return RuleFields(
        table,
        standard=standard,
        steps=found.sigma,
        mapped=found.mappings if mapped is None else mapped,
        own=own or {},
    )


def _where(
    fields: RuleFields, detection: dict | list[dict], **logsource: str
) -> tuple[str, list[str]]:
    rule = {
        "title": "t",
        "logsource": logsource,
        "detection": {"selection": detection, "condition": "selection"},
    }
    return convert_detection_to_where(rule, fields)


@pytest.mark.parametrize(
    ("table", "mapped", "own", "read"),
    [
        pytest.param(
            {"cmd": "String"} | JSON, {"process.command_line": "cmd"}, {}, "`cmd`", id="map"
        ),
        pytest.param(
            {"process_command_line": "String"} | JSON,
            None,
            {},
            "`process_command_line`",
            id="dots_as_underscores",
        ),
        pytest.param(
            {"process.command_line": "String"} | JSON,
            {},
            {},
            "`process.command_line`",
            id="column_of_that_name",
        ),
        pytest.param(
            JSON,
            {"process.command_line": FieldTarget(column="gone", json_path="raw.cmd")},
            {},
            ".`raw.cmd`",
            id="path_the_map_gives",
        ),
        pytest.param(JSON, None, {}, ".`process.command_line`", id="path_of_that_name"),
        pytest.param(
            {"process_command_line": "String", "ours": "String"} | JSON,
            None,
            {"CommandLine": "ours"},
            "`ours`",
            id="the_source_maps_it",
        ),
        pytest.param(
            {"process_command_line": "String"} | JSON,
            None,
            {"CommandLine": "gone"},
            "`process_command_line`",
            id="the_source_maps_it_to_no_column",
        ),
    ],
)
@pytest.mark.parametrize("product", ["windows", "linux", "macos"])
def test_a_field_is_read_from_the_first_place_that_has_it(product, table, mapped, own, read):
    fields = _fields(table, mapped=mapped, own=own)
    where, missing = _where(
        fields, {"CommandLine": "x"}, product=product, category="process_creation"
    )
    assert read in where
    assert missing == []


@pytest.mark.parametrize(
    ("table", "mapped", "read"),
    [
        (JSON, {}, "dynamicElement(_json.`process.args`, 'Array(Nullable(String))')[2]"),
        ({"process_args": "Array(String)"} | JSON, {}, "arrayElementOrNull(`process_args`, 2)"),
        (
            {"process_args": "Array(LowCardinality(String))"},
            {},
            "arrayElementOrNull(`process_args`, 2)",
        ),
        (
            {"argv": "Array(String)"} | JSON,
            {"process.args": "argv"},
            "arrayElementOrNull(`argv`, 2)",
        ),
        ({"process_args": "String"}, {}, None),
    ],
)
def test_one_item_of_a_list_is_read_by_its_position(table, mapped, read):
    fields = _fields(table | {"known": "String"}, "sigma", mapped=mapped)
    where, missing = _where(fields, [{"process.args[1]": "x"}, {"known": "y"}], product="linux")
    assert (read in where) if read else missing[0] == "process.args[1]"


def test_a_field_on_neither_the_table_nor_json_is_named():
    table = {"process_command_line": "String"}
    detection = [{"CommandLine": "x"}, {"CurrentDirectory": "y"}, {"User": "z"}]
    fields = _fields(table, own={"User": "gone"})
    _, missing = _where(fields, detection, product="linux", category="process_creation")
    assert missing == ["process.working_directory", "user.name"]
    with pytest.raises(NoReadableFieldError, match="working_directory"):
        _where(fields, {"CurrentDirectory": "y"}, product="linux", category="process_creation")


def test_a_source_with_the_rules_names_reads_them_as_they_are():
    fields = _fields(JSON, "sigma", mapped={})
    where, _ = _where(fields, {"eventName": "x"}, product="aws", service="cloudtrail")
    assert ".`eventName`" in where


def test_a_product_the_standard_leaves_out_is_an_error():
    with pytest.raises(UnknownMappingError, match="aws"):
        _where(_fields(JSON), {"eventName": "x"}, product="aws", service="cloudtrail")


def test_the_channel_a_rule_names_is_tested_only_where_the_source_has_it():
    detection = {"EventID": 4624}
    source = {"product": "windows", "service": "security"}
    assert "winlog.channel" in _where(_fields(JSON), detection, **source)[0]
    where, missing = _where(_fields({"event_code": "String"}), detection, **source)
    assert ("channel" in where, missing) == (False, [])


@pytest.mark.parametrize(
    ("product", "service", "field", "name"),
    [
        ("linux", None, "Image", "process.executable"),
        ("macos", None, "ParentCommandLine", "process.parent.command_line"),
        ("linux", None, "DestinationHostname", "destination.domain"),
        ("linux", "auditd", "type", "auditd.log.record_type"),
        ("linux", "auditd", "exe", "process.executable"),
        ("linux", "auditd", "a1", "auditd.log.a1"),
        ("linux", "auditd", "SYSCALL", "auditd.log.SYSCALL"),
        ("windows", None, "TargetFilename", "file.path"),
        ("kubernetes", "audit", "verb", "kubernetes.audit.verb"),
    ],
)
def test_the_elastic_names_a_rules_fields_get(product, service, field, name):
    source = {"service": service} if service else {"category": "file_event"}
    where, _ = _where(_fields(JSON, mapped={}), {field: "x"}, product=product, **source)
    assert f".`{name}`" in where


@pytest.mark.parametrize("standard", sorted(known_standards()))
def test_every_mapping_a_standard_names_is_installed(standard):
    fields = _fields(JSON, standard)
    for product in SHIPPED.get_map(standard).sigma:
        assert fields.renaming(product) is not None


def test_no_code_here_names_a_field_of_a_standard():
    names = {name for each in known_standards() for name in SHIPPED.get_map(each).mappings}
    dotted = re.compile("|".join(rf"['\"]{re.escape(n)}['\"]" for n in names if "." in n))
    [folder] = dfe_engine.sigma.__path__
    found = {
        path.name: hits
        for path in Path(folder).rglob("*.py")
        if (hits := dotted.findall(path.read_text(encoding="utf-8")))
    }
    assert found == {}
