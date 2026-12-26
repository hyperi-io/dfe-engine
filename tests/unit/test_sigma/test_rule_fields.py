#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_rule_fields.py
#  Purpose:      A Sigma rule finds its fields on a source's table by any naming standard
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where a rule's fields are read from, and the renaming data the standards ship with."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from sigma.rule import SigmaLogSource

import dfe_engine.sigma
from dfe_engine.clickhouse.quoting import quote_literal
from dfe_engine.fieldmap.models import LogSources, Renames
from dfe_engine.fieldmap.registry import FieldMapRegistry, known_standards
from dfe_engine.sigma.condition import AllOf, AnyOf, Constant, Number, Text, Truth
from dfe_engine.sigma.log_source import UnboundLogSourceError, log_source_test
from dfe_engine.sigma.naming import UnknownMappingError, UnknownValueError
from dfe_engine.sigma.propagation import (
    Converted,
    NoReadableFieldError,
    convert_detection_to_where,
)
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.source.models import FieldTarget, LogSource
from tests.support.clickhouse_local import clickhouse_local

SHIPPED = FieldMapRegistry("")
JSON = {"_json": "JSON"}


def _fields(
    table: dict[str, str], standard: str = "ecs", mapped=None, own=None, log_sources=()
) -> RuleFields:
    found = SHIPPED.get_map(standard)
    return RuleFields(
        table,
        standard=standard,
        steps=found.sigma,
        mapped=found.mappings if mapped is None else mapped,
        own=own or {},
        log_sources=log_sources,
    )


def _where(fields: RuleFields, detection: dict | list[dict], **logsource: str) -> Converted:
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
    converted = _where(fields, {"CommandLine": "x"}, product=product, category="process_creation")
    assert read in converted.condition
    assert converted.missing == []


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
    converted = _where(fields, [{"process.args[1]": "x"}, {"known": "y"}], product="linux")
    assert (read in converted.where) if read else converted.missing[0] == "process.args[1]"


def test_a_field_on_neither_the_table_nor_json_is_named():
    table = dict.fromkeys(("process_command_line", "event_category", "event_type"), "String")
    detection = [{"CommandLine": "x"}, {"CurrentDirectory": "y"}, {"User": "z"}]
    fields = _fields(table, own={"User": "gone"})
    source = {"product": "linux", "category": "process_creation"}
    missing = _where(fields, detection, **source).missing
    assert missing == ["process.working_directory", "user.name"]
    with pytest.raises(NoReadableFieldError, match="working_directory"):
        _where(fields, {"CurrentDirectory": "y"}, **source)


def test_a_source_with_the_rules_names_reads_them_as_they_are():
    fields = _fields(JSON, "sigma", mapped={})
    assert ".`eventName`" in _where(fields, {"eventName": "x"}, product="aws").where


def test_a_product_the_standard_leaves_out_is_an_error():
    with pytest.raises(UnknownMappingError, match="aws"):
        _where(_fields(JSON), {"eventName": "x"}, product="aws", service="cloudtrail")


def _two_names(table: dict[str, str]) -> Converted:
    """Leave events out by a0, which is read as x or y."""
    steps = {"*": [Renames(fields={"a0": ["x", "y"]})]}
    rule = {
        "title": "t",
        "logsource": {"product": "linux"},
        "detection": {
            "selection": {"k": "1"},
            "filter": {"a0": "v"},
            "condition": "selection and not filter",
        },
    }
    fields = RuleFields(table, standard="ours", steps=steps, mapped={}, own={})
    return convert_detection_to_where(rule, fields)


@pytest.mark.parametrize(
    ("standard", "table", "own", "read"),
    [
        ("ecs", JSON, {}, ".`network.direction` AS Nullable(String))) = 'egress'"),
        ("sigma", JSON | {"network_direction": "String"}, {}, "`network_direction`) = 'egress'"),
        ("sigma", JSON, {}, ".`Initiated` AS Nullable(String))) = 'true'"),
        ("sigma", JSON | {"mine": "String"}, {"Initiated": "mine"}, "`mine`) = 'true'"),
    ],
    ids=["renamed", "the_standards_column", "the_rules_own_name", "the_sources_own"],
)
def test_a_value_is_translated_only_where_the_standards_field_is_read(standard, table, own, read):
    fields = _fields(table, standard, own=own)
    source = {"product": "linux", "category": "network_connection"}
    assert read in _where(fields, {"Initiated": "true"}, **source).condition


def test_a_field_the_source_maps_itself_is_not_refused():
    table = JSON | dict.fromkeys(("Details", "winlog_channel", "event_code"), "String")
    fields = _fields(table, own={"Details": "Details"})
    source = {"product": "windows", "category": "registry_set"}
    written = "DWORD (0x00000001)"
    assert "`Details`" in _where(fields, {"Details": written}, **source).condition
    with pytest.raises(UnknownValueError, match="Details"):
        _where(_fields(JSON), {"Details": written}, **source)


@pytest.mark.parametrize("name", ["x", "y"])
def test_one_of_two_names_is_enough_to_leave_events_out_by(name):
    converted = _two_names({"k": "String", name: "String"})
    assert (f"`{name}`" in converted.condition, converted.missing) == (True, [])


def test_a_rule_leaving_events_out_by_a_field_under_neither_name_is_refused():
    with pytest.raises(NoReadableFieldError, match="x, y"):
        _two_names({"k": "String"})


SYSMON = "Microsoft-Windows-Sysmon/Operational"


def _channel(value: str) -> Text:
    return Text("channel", (value,))


def _event(channel: str, code: int) -> AllOf:
    return AllOf((_channel(channel), Number("code", "=", code)))


PROCESS = AnyOf((_event("sysmon", 1), _event("Security", 4688)))
ENTRIES = [
    LogSource(
        category="process_creation",
        where=[{"channel": "sysmon", "code": 1}, {"channel": "Security", "code": 4688}],
    ),
    LogSource(service="security", where=[{"channel": "Security"}]),
    LogSource(category="process_creation", service="own", where=[{"channel": "own"}]),
    LogSource(category="all", where=[]),
    LogSource(category="lists", where=[{"code": [1, "two"], "signed": True}]),
    LogSource(category="either", where=[{"gone": "a"}, {"channel": "b"}]),
    LogSource(category="neither", where=[{"gone": "a", "channel": "b"}, {"lost": 1}]),
]


@pytest.mark.parametrize(
    ("logsource", "test"),
    [
        ({"category": "process_creation"}, PROCESS),
        ({"category": "Process_Creation", "product": "windows"}, PROCESS),
        (
            {"category": "process_creation", "service": "security"},
            AllOf((PROCESS, _channel("Security"))),
        ),
        ({"category": "process_creation", "service": "own"}, _channel("own")),
        ({"category": "all"}, Constant(True)),
        ({"category": "all", "service": "security"}, _channel("Security")),
        (
            {"category": "lists"},
            AllOf(
                (
                    AnyOf((Number("code", "=", 1), Text("code", ("two",)))),
                    Truth("signed", True),
                )
            ),
        ),
        ({"category": "either"}, _channel("b")),
        ({"product": "windows"}, Constant(True)),
    ],
)
def test_a_log_source_is_a_test_of_its_own(logsource, test):
    rule = SigmaLogSource(**logsource)
    assert log_source_test(ENTRIES, rule, {"channel", "code", "signed"}) == test


@pytest.mark.parametrize(
    ("logsource", "says"),
    [
        ({"category": "file_access"}, "no log source entry for category 'file_access'"),
        ({"service": "sysmon"}, "no log source entry for service 'sysmon'"),
        (
            {"category": "process_creation", "service": "sysmon"},
            "no log source entry for service 'sysmon'",
        ),
        ({"category": "neither"}, "no field gone, lost, which tells category 'neither'"),
    ],
)
def test_a_log_source_the_source_cant_tell_apart_is_refused_by_name(logsource, says):
    with pytest.raises(UnboundLogSourceError, match=says):
        log_source_test(ENTRIES, SigmaLogSource(**logsource), {"channel", "code"})


PROCESS_RULE = {"product": "windows", "category": "process_creation"}


@pytest.mark.parametrize(
    ("table", "log_sources", "reads"),
    [
        pytest.param(
            JSON,
            [],
            [".`winlog.channel`", ".`event.code`", "'4688'", SYSMON.lower()],
            id="the_standards",
        ),
        pytest.param(
            {"winlog_channel": "String", "event_code": "UInt16"} | JSON,
            [],
            ["lower(`winlog_channel`)", "toString(`event_code`) = '1'"],
            id="columns",
        ),
        pytest.param(
            JSON,
            [LogSource(category="process_creation", where=[{"kind": "exec"}])],
            [".`kind`", "'exec'"],
            id="the_source_replaces_it",
        ),
        pytest.param(
            {"process_command_line": "String"},
            [LogSource(category="process_creation", where=[])],
            [],
            id="one_table_for_the_events",
        ),
    ],
)
def test_the_log_source_test_is_kept_apart_from_the_rules_own(table, log_sources, reads):
    fields = _fields(table, log_sources=log_sources)
    converted = _where(fields, {"CommandLine": "x"}, **PROCESS_RULE)
    assert all(read in converted.log_source for read in reads)
    assert bool(converted.log_source) == bool(reads)
    assert "channel" not in converted.condition
    assert converted.where == (
        f"({converted.log_source} AND {converted.condition})" if reads else converted.condition
    )


@pytest.mark.parametrize(
    ("table", "logsource", "says"),
    [
        (JSON, {"product": "windows", "category": "file_access"}, "category 'file_access'"),
        (JSON, {"product": "windows", "service": "nothing"}, "service 'nothing'"),
        ({"process_command_line": "String", "event_code": "String"}, PROCESS_RULE, "winlog.chan"),
    ],
)
def test_a_rule_whose_log_source_the_source_cant_tell_is_refused(table, logsource, says):
    with pytest.raises(UnboundLogSourceError, match=says):
        _where(_fields(table), {"CommandLine": "x"}, **logsource)


def test_a_package_test_no_entry_replaces_refuses_the_rule():
    logsource = {"product": "windows", "category": "registry_delete"}
    with pytest.raises(UnboundLogSourceError, match="category 'registry_delete'"):
        _where(_fields(JSON, "cim"), {"TargetObject": "x"}, **logsource)


def test_a_rule_left_with_only_its_log_source_test_is_refused():
    table = dict.fromkeys(("winlog_channel", "event_code"), "String")
    rule = {
        "title": "t",
        "logsource": PROCESS_RULE,
        "detection": {"selection": {"User": "x"}, "condition": "not selection"},
    }
    with pytest.raises(NoReadableFieldError, match=r"user\.name"):
        convert_detection_to_where(rule, _fields(table, mapped={}))


def test_a_log_source_in_capitals_reads_as_the_same_one():
    capitals = {"product": "Windows", "category": "Process_Creation"}
    fields = _fields(JSON)
    detection = {"CommandLine": "x"}
    assert _where(fields, detection, **capitals) == _where(fields, detection, **PROCESS_RULE)


@pytest.mark.parametrize(
    ("standard", "table", "own", "detection", "read"),
    [
        pytest.param(
            "sigma",
            {"my_eid": "String", "Channel": "String", "CommandLine": "String"},
            {"EventID": "my_eid"},
            {"CommandLine": "x"},
            "`my_eid` = '1'",
            id="a_field_the_log_source_tests",
        ),
        pytest.param(
            "cim",
            {"our_image": "String"},
            {"Image": "our_image"},
            {"Image": "x"},
            "`our_image`",
            id="a_package_that_checks_field_names",
        ),
    ],
)
def test_the_sources_own_mapping_reads_wherever_the_field_is_tested(
    standard, table, own, detection, read
):
    events = LogSource(category="process_creation", where=[])
    log_sources = [events] if standard == "cim" else []
    fields = _fields(table, standard, mapped={}, own=own, log_sources=log_sources)
    assert read in _where(fields, detection, **PROCESS_RULE).where


@pytest.mark.parametrize("name", ["tags.sigma:id", "sigma:id"])
def test_no_field_name_is_taken_for_one_the_source_maps(name):
    fields = _fields(JSON, "sigma", mapped={})
    assert f".`{name}`" in _where(fields, {name: "x"}, product="aws").where


EVENTS = [
    ("sysmon_1", SYSMON, "1"),
    ("sysmon_case", SYSMON.upper(), 1),
    ("security_4688", "Security", 4688),
    ("sysmon_3", SYSMON, 3),
    ("security_1", "Security", 1),
    ("no_code", "Security", None),
    ("no_channel", None, 1),
]


def _column_row(name: str, channel: str | None, code: str | int | None) -> str:
    held = quote_literal(channel) if channel else "NULL"
    return f"({quote_literal(name)}, {held}, {code or 'NULL'}, 'x')"


def _json_row(name: str, channel: str | None, code: str | int | None) -> str:
    event: dict = {"process": {"command_line": "x"}}
    if channel:
        event["winlog"] = {"channel": channel}
    if code:
        event["event"] = {"code": code}
    return f"({quote_literal(name)}, {quote_literal(json.dumps(event))})"


@pytest.mark.parametrize(
    ("table", "row"),
    [
        pytest.param(
            {
                "id": "String",
                "winlog_channel": "Nullable(String)",
                "event_code": "Nullable(UInt16)",
                "process_command_line": "String",
            },
            _column_row,
            id="columns",
        ),
        pytest.param({"id": "String", "_json": "JSON"}, _json_row, id="json"),
    ],
)
def test_a_process_rule_reads_sysmon_1_and_security_4688_alone(table, row):
    converted = _where(_fields(table), {"CommandLine": "x"}, **PROCESS_RULE)
    declared = ", ".join(f"{name} {ch_type}" for name, ch_type in table.items())
    rows = ", ".join(row(*event) for event in EVENTS)
    query = f"SELECT id FROM VALUES('{declared}', {rows}) WHERE {converted.where} ORDER BY id"
    done = subprocess.run(
        [*clickhouse_local(), "--query", query],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert done.stdout.split() == ["security_4688", "sysmon_1", "sysmon_case"]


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
    converted = _where(_fields(JSON, mapped={}), {field: "x"}, product=product, **source)
    assert f".`{name}`" in converted.condition


@pytest.mark.parametrize("standard", sorted(known_standards()))
def test_every_mapping_a_standard_names_is_installed(standard):
    fields = _fields(JSON, standard)
    for product in SHIPPED.get_map(standard).sigma:
        assert fields.renaming(SigmaLogSource(product=product)) is not None


def _names_of(standard: str) -> set[str]:
    """Every field name the standard's data holds."""
    found = SHIPPED.get_map(standard)
    names = set(found.mappings)
    for step in [step for steps in found.sigma.values() for step in steps]:
        if isinstance(step, Renames):
            for held in step.fields.values():
                names.update([held] if isinstance(held, str) else held)
        elif isinstance(step, LogSources):
            names.update(f for e in step.log_sources for tests in e.where for f in tests)
    return names


def test_the_fields_a_rule_reads_are_the_ones_the_data_names():
    entry = LogSource(category="process_creation", where=[{"zz.kind": "zz"}])
    steps = {"*": [Renames(fields={"Image": "zz.image"}), LogSources(log_sources=[entry])]}
    fields = RuleFields(JSON, standard="ours", steps=steps, mapped={}, own={})
    converted = _where(fields, {"Image": "x"}, category="process_creation")
    assert ".`zz.image`" in converted.condition
    assert ".`zz.kind`" in converted.log_source


def test_no_code_here_names_a_field_of_a_standard():
    names = {name for each in known_standards() for name in _names_of(each)}
    dotted = re.compile("|".join(rf"['\"]{re.escape(n)}['\"]" for n in names if "." in n))
    [folder] = dfe_engine.sigma.__path__
    found = {
        path.name: hits
        for path in Path(folder).rglob("*.py")
        if (hits := dotted.findall(path.read_text(encoding="utf-8")))
    }
    assert found == {}
