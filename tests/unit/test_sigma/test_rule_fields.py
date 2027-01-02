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
from sigma.rule import SigmaLogSource, SigmaRule

import dfe_engine.sigma
from dfe_engine.clickhouse.quoting import quote_literal
from dfe_engine.fieldmap.models import LogSources, Renames, Values
from dfe_engine.fieldmap.registry import FieldMapRegistry, known_standards
from dfe_engine.sigma.condition import rule_condition
from dfe_engine.sigma.convert import Converted, NoReadableFieldError, convert_detection_to_where
from dfe_engine.sigma.log_source import UnboundLogSourceError, log_source_test
from dfe_engine.sigma.naming import UnknownMappingError, UnknownValueError, marked
from dfe_engine.sigma.nodes import (
    ANY,
    ONE,
    AllOf,
    AnyOf,
    Constant,
    Missing,
    Node,
    Not,
    Number,
    SameAs,
    Text,
    Truth,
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
        pytest.param(
            {"process_command_line": "String"} | JSON,
            None,
            {"CommandLine": " "},
            "`process_command_line`",
            id="the_source_maps_it_to_a_blank",
        ),
        pytest.param(
            {"process_command_line": "String"} | JSON,
            None,
            {"CommandLine": FieldTarget(json_path="a`b")},
            "`process_command_line`",
            id="the_source_maps_it_to_no_path",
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
    # The process entry's list form is left out too: no column has a first item.
    listed = ["event.category[0]", "event.type[0]"]
    assert missing == [*listed, "process.working_directory", "user.name"]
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


@pytest.mark.parametrize(
    ("own", "compared"),
    [({}, "'normalized'"), ({"F": "canonical"}, "'raw'")],
    ids=["the_standards_field", "the_sources_own"],
)
def test_a_value_is_left_alone_where_the_source_maps_the_field_itself(own, compared):
    values = Values(values={"F": {"raw": "normalized"}})
    steps = {"*": [values, Renames(fields={"F": "canonical"})]}
    fields = RuleFields({"canonical": "String"}, standard="ours", steps=steps, mapped={}, own=own)
    rule = {
        "title": "t",
        "logsource": {"product": "linux"},
        "detection": {"selection": {"F": "raw"}, "condition": "selection"},
    }

    where = convert_detection_to_where(rule, fields).where

    assert f"`canonical`) = {compared}" in where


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
    found, _ = log_source_test(ENTRIES, [], rule, {"channel", "code", "signed"})
    assert found == test


def test_an_alternative_left_out_names_the_field_it_needed():
    rule = SigmaLogSource(category="either")
    assert log_source_test(ENTRIES, [], rule, {"channel"}) == (_channel("b"), {"gone"})


def _entry(channel: str, category: str | None = None, service: str | None = None) -> LogSource:
    return LogSource(category=category, service=service, where=[{"channel": channel}])


FACETS = [_entry("cat", "c"), _entry("svc", service="s"), _entry("pair", "c", "s")]
# A source declaring a facet holds that one's events alone.
DECLARED_CATEGORY = LogSource(category="c", where=[])
DECLARED_SERVICE = LogSource(service="s", where=[])


@pytest.mark.parametrize(
    ("source", "test"),
    [
        pytest.param([], _channel("pair"), id="the_standards_pair"),
        pytest.param(
            [_entry("mine", "c")],
            AllOf((_channel("mine"), _channel("svc"))),
            id="the_sources_category",
        ),
        pytest.param(
            [_entry("mine", service="s")],
            AllOf((_channel("cat"), _channel("mine"))),
            id="the_sources_service",
        ),
        pytest.param([_entry("mine", "c", "s")], _channel("mine"), id="the_sources_pair"),
        pytest.param([DECLARED_CATEGORY], _channel("svc"), id="a_declared_category"),
        pytest.param([DECLARED_CATEGORY, DECLARED_SERVICE], Constant(True), id="both_declared"),
    ],
)
def test_the_sources_entries_win_for_every_facet_they_cover(source, test):
    rule = SigmaLogSource(category="c", service="s")
    assert log_source_test(FACETS, source, rule, {"channel"}) == (test, set())


def test_a_facet_only_a_pair_covers_is_refused_where_the_source_covers_the_other():
    rule = SigmaLogSource(category="c", service="s")
    with pytest.raises(UnboundLogSourceError, match="no log source entry for service 's'"):
        log_source_test([_entry("pair", "c", "s")], [DECLARED_CATEGORY], rule, {"channel"})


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
        log_source_test(ENTRIES, [], SigmaLogSource(**logsource), {"channel", "code"})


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


@pytest.mark.parametrize(
    ("standard", "own", "read"),
    [
        pytest.param("ecs", {}, ".`event.code`", id="unmapped"),
        pytest.param("ecs", {"EventID": "my_eid"}, "`my_eid`", id="by_its_sigma_name"),
        pytest.param("ecs", {"event.code": "my_eid"}, "`my_eid`", id="by_the_standards_name"),
        pytest.param("sigma", {"EventID": "my_eid"}, "`my_eid`", id="the_names_coincide"),
    ],
)
def test_a_log_source_test_reads_through_the_sources_own_mapping(standard, own, read):
    fields = _fields({"my_eid": "String"} | JSON, standard, own=own)
    assert read in _where(fields, {"CommandLine": "x"}, **PROCESS_RULE).log_source


DIRECTION = {"category": "network_connection", "product": "linux"}
PLACED = {"Initiated": "way", "network.direction": "way"}


@pytest.mark.parametrize(
    ("standard", "table", "mapped", "own", "read"),
    [
        pytest.param("sigma", {"way": "String"}, PLACED, {}, "(`way`) = 'egress'", id="placed"),
        pytest.param(
            "sigma",
            {"way": "String"},
            PLACED,
            {"Initiated": "way"},
            "(`way`) = 'egress'",
            id="a_copy_putting_it_in_the_same_place",
        ),
        pytest.param(
            "sigma",
            {"way": "String", "raw": "String"},
            PLACED,
            {"Initiated": "raw"},
            "(`raw`) = 'true'",
            id="mapped_somewhere_else",
        ),
        pytest.param("sigma", JSON, {"Custom": "c"}, {}, ".`Initiated`", id="a_field_nothing_maps"),
        pytest.param(
            "sigma", JSON, PLACED, {}, "'true'", id="a_table_without_the_column_the_map_names"
        ),
        pytest.param("ecs", JSON, {}, {}, "'egress'", id="a_field_the_standard_renames"),
        pytest.param(
            "ecs",
            {"way": "String"},
            PLACED,
            {"Initiated": "way"},
            "(`way`) = 'egress'",
            id="ecs_same_place",
        ),
        pytest.param(
            "ecs",
            {"way": "String", "raw": "String"},
            PLACED,
            {"Initiated": "raw"},
            "(`raw`) = 'true'",
            id="ecs_somewhere_else",
        ),
    ],
)
def test_a_value_is_translated_only_where_the_standards_map_puts_the_field(
    standard, table, mapped, own, read
):
    fields = _fields(table, standard, mapped=mapped, own=own, log_sources=[NETWORK])
    where = _where(fields, {"Initiated": "true"}, **DIRECTION).condition
    assert read.lower() in where.lower()


NETWORK = LogSource(category="network_connection", where=[])


@pytest.mark.parametrize(
    ("own", "refused"),
    [({}, True), ({"User": "account"}, False), ({"User": "user_name"}, True)],
    ids=["unmapped", "mapped_somewhere_else", "mapped_where_the_standard_puts_it"],
)
def test_a_lost_value_is_refused_unless_the_source_holds_the_field_elsewhere(own, refused):
    table = dict.fromkeys(("account", "user_name", "winlog_channel", "event_code"), "String")
    fields = _fields(table, mapped={"user.name": "user_name"}, own=own)
    detection = {"User|contains": "AUTHORI"}
    if refused:
        with pytest.raises(UnknownValueError, match="don't hold User"):
            _where(fields, detection, **PROCESS_RULE)
    else:
        assert "`account`" in _where(fields, detection, **PROCESS_RULE).condition


def _tested(fields: RuleFields, detection: dict, **logsource: str) -> Node:
    rule = SigmaRule.from_dict(
        {
            "title": "t",
            "logsource": logsource,
            "detection": {"selection": detection, "condition": "selection"},
        }
    )
    return rule_condition(rule, fields.renaming(rule.logsource))


def _domain(*parts, cased: bool = False) -> Text:
    return Text("user.domain", parts, cased=cased)


def _name(*parts, cased: bool = False) -> Text:
    return Text("user.name", parts, cased=cased)


@pytest.mark.parametrize(
    ("test", "value", "tree"),
    [
        ("User", "D\\n", AllOf((_domain("D"), _name("n")))),
        ("User", "*\\n", _name("n")),
        ("User|endswith", "\\n", _name("n")),
        ("User", "D\\\\*", _domain("D")),
        ("User|startswith", "D\\", _domain("D")),
        ("User", "*\\\\*", _domain(ANY)),
        ("User", "**\\n", _name("n")),
        ("User", "D\\\\**", _domain("D")),
        ("User", "D\\adm_*", AllOf((_domain("D"), _name("adm_", ANY)))),
        ("User", "D?\\n", AllOf((_domain("D", ONE), _name("n")))),
        ("User|contains", "D\\n", AllOf((_domain(ANY, "D"), _name("n", ANY)))),
        ("User|cased", "D\\n", AllOf((_domain("D", cased=True), _name("n", cased=True)))),
        ("User", "NT AUTHORITY\\SYSTEM", AllOf((_domain("NT AUTHORITY"), _name("SYSTEM")))),
        ("User", "n", _name("n")),
        ("User", None, Missing("user.name")),
        (
            "User",
            ["D\\a", "b", "*\\c"],
            AnyOf((_name("b"), AllOf((_domain("D"), _name("a"))), _name("c"))),
        ),
        (
            "User|contains|all",
            ["D\\a", "b"],
            AllOf((_name(ANY, "b", ANY), AllOf((_domain(ANY, "D"), _name("a", ANY))))),
        ),
        (
            "User|neq",
            ["D\\a", "b"],
            AllOf((Not(_name("b")), AnyOf((Not(_domain("D")), Not(_name("a")))))),
        ),
    ],
)
def test_an_account_is_tested_by_its_domain_and_its_name(test, value, tree):
    assert _tested(_fields(JSON), {test: value}, **PROCESS_RULE) == tree


APART = r"the domain and the name of User.* apart, .* as AccountDomain and User"


@pytest.mark.parametrize(
    ("test", "value", "says"),
    [
        ("User", "A\\B\\n", APART),
        ("User", "\\n", APART),
        ("User|endswith", "D\\", APART),
        ("User|contains", "\\n", APART),
        ("User|contains", "D\\", APART),
        ("User|windash|contains", " -D\\n", APART),
        ("User|re", "D\\\\n", APART),
        ("User|re", "svc_\\d", "no regex can test it"),
        ("User", "D\\AUTHORI", "don't hold User 'AUTHORI'"),
        ("User", ["D\\n", "AUTHORI"], "don't hold User 'AUTHORI'"),
    ],
)
def test_an_account_no_test_can_split_is_refused(test, value, says):
    with pytest.raises(UnknownValueError, match=says):
        _tested(_fields(JSON), {test: value}, **PROCESS_RULE)


SPLIT = Values(refused={"User": ["\\"]})
APART_NAMES = Renames(fields={"User": "who", "AccountDomain": "where"})


@pytest.mark.parametrize(
    ("steps", "mapped", "own", "tree"),
    [
        ([SPLIT, APART_NAMES], {}, {}, AllOf((Text("where", ("D",)), Text("who", ("n",))))),
        (
            [SPLIT],
            {"AccountDomain": "realm"},
            {},
            AllOf((Text("AccountDomain", ("D",)), Text("User", ("n",)))),
        ),
        (
            [SPLIT, APART_NAMES],
            {},
            {"AccountDomain": "realm"},
            AllOf((Text(marked("AccountDomain"), ("D",)), Text("who", ("n",)))),
        ),
        (
            [SPLIT],
            {},
            {"AccountDomain": "realm"},
            AllOf((Text(marked("AccountDomain"), ("D",)), Text("User", ("n",)))),
        ),
        (
            [Values(values={"AccountDomain": {"D": "corp"}}), SPLIT, APART_NAMES],
            {},
            {},
            AllOf((Text("where", ("corp",)), Text("who", ("n",)))),
        ),
        ([Renames(fields={"AccountDomain": "where"})], {}, {}, Text("User", ("D\\n",))),
        ([SPLIT], {}, {}, None),
    ],
    ids=[
        "both_renamed",
        "domain_placed",
        "source_maps_a_renamed_domain",
        "source_alone_maps_the_domain",
        "domain_written_another_way",
        "account_kept_whole",
        "no_domain_field",
    ],
)
def test_an_account_is_split_only_where_the_standard_splits_it(steps, mapped, own, tree):
    fields = RuleFields(
        JSON | {"realm": "String"}, standard="ours", steps={"*": steps}, mapped=mapped, own=own
    )
    if tree is None:
        with pytest.raises(UnknownValueError, match="ours's events don't hold User"):
            _tested(fields, {"User": "D\\n"}, **PROCESS_RULE)
    else:
        assert _tested(fields, {"User": "D\\n"}, **PROCESS_RULE) == tree


@pytest.mark.parametrize("mapped", [{"AccountDomain": "realm"}, {}], ids=["no_column", "no_field"])
def test_an_account_of_any_domain_needs_no_domain(mapped):
    fields = RuleFields(
        {"User": "String"}, standard="ours", steps={"*": [SPLIT]}, mapped=mapped, own={}
    )
    assert _tested(fields, {"User|endswith": "\\n"}, **PROCESS_RULE) == Text("User", ("n",))


@pytest.mark.parametrize(
    ("test", "name"),
    [("AccountName", "user.name"), ("TargetUserName", "winlog.event_data.TargetUserName")],
)
def test_a_field_that_holds_a_bare_name_is_not_split(test, name):
    assert _tested(_fields(JSON), {test: "D\\n"}, **PROCESS_RULE) == Text(name, ("D\\n",))


def test_a_source_that_holds_the_account_itself_reads_it_whole():
    fields = _fields(JSON | {"account": "String"}, own={"User": "account"})
    condition = _where(fields, {"User": "D\\n"}, **PROCESS_RULE).condition
    assert ("`account`" in condition, "user.domain" in condition) == (True, False)


def test_a_standard_with_no_domain_refuses_an_account():
    with pytest.raises(UnknownValueError, match=r"cim's events don't hold User"):
        _tested(_fields(JSON, "cim"), {"User": "D\\n"}, **PROCESS_RULE)
    any_domain = _tested(_fields(JSON, "cim"), {"User": "*\\n"}, **PROCESS_RULE)
    assert any_domain == _tested(_fields(JSON, "cim"), {"User": "n"}, **PROCESS_RULE)


def test_a_source_with_no_domain_cant_answer_a_test_that_names_one():
    table = dict.fromkeys(("user_name", "winlog_channel", "event_code"), "String")
    with pytest.raises(NoReadableFieldError, match=r"user\.domain"):
        _where(_fields(table), {"User": "D\\n"}, **PROCESS_RULE)


def test_a_field_mapped_to_the_column_its_name_would_find_is_not_refused():
    column = "winlog_event_data_SourceIsIpv6"
    table = dict.fromkeys((column, "winlog_channel", "event_code"), "String")
    source = {"product": "windows", "category": "network_connection"}
    mapped = _fields(table, own={"SourceIsIpv6": column})
    assert f"`{column}`" in _where(mapped, {"SourceIsIpv6": "false"}, **source).condition
    with pytest.raises(UnknownValueError, match="SourceIsIpv6"):
        _where(_fields(table), {"SourceIsIpv6": "false"}, **source)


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


def _rule_of(category: str, detection: dict) -> SigmaRule:
    return SigmaRule.from_dict(
        {
            "title": "t",
            "logsource": {"category": category, "product": "windows"},
            "detection": {"selection": detection, "condition": "selection"},
        }
    )


def test_a_field_the_standard_refuses_leaves_the_other_rules_renamed():
    rule = _rule_of("process_creation", {"CommandLine|contains": "x"})
    fields = _fields({"c": "String"}, "cim", own={"NoSuchField": "c"})

    assert rule_condition(rule, fields.renaming(rule.logsource))


@pytest.mark.parametrize("column", ["c", "NoSuchField"])
def test_a_field_the_standard_refuses_is_read_where_the_source_maps_it(column):
    fields = _fields({column: "String"}, "cim", own={"NoSuchField": column})
    found = _tested(fields, {"NoSuchField": "x"}, **PROCESS_RULE)
    assert found == Text(marked("NoSuchField"), ("x",))


def test_a_field_the_source_maps_is_compared_with_the_standards_name_of_another():
    fields = _fields(JSON | {"img": "String"}, "cim", own={"Image": "img"})
    found = _tested(fields, {"Image|fieldref": "ParentImage"}, **PROCESS_RULE)
    assert found == SameAs(marked("Image"), "parent_process_path", "whole", cased=False)


@pytest.mark.parametrize(
    ("own", "detection"),
    [
        ({}, {"TargetUserName|fieldref": "User"}),
        ({}, {"User|fieldref": "TargetUserName"}),
        ({"Image": "img"}, {"Image|fieldref": "User"}),
    ],
    ids=["the_reference", "the_field", "beside_the_sources_own"],
)
def test_a_comparison_with_a_field_of_lost_values_is_refused(own, detection):
    fields = _fields(JSON | {"img": "String"}, own=own)
    with pytest.raises(UnknownValueError, match="every User value"):
        _tested(fields, detection, **PROCESS_RULE)


def test_a_comparison_with_a_field_the_source_holds_itself_is_not_refused():
    fields = _fields(JSON | {"account": "String"}, own={"User": "account"})
    found = _tested(fields, {"TargetUserName|fieldref": "User"}, **PROCESS_RULE)
    read = "winlog.event_data.TargetUserName"
    assert found == SameAs(read, marked("User"), "whole", cased=False)


@pytest.mark.parametrize("name", ["", "a`b"])
def test_a_name_no_json_path_can_spell_is_a_field_the_source_lacks(name):
    assert name not in _fields(JSON)


def test_a_list_item_is_read_from_the_event_where_the_column_holds_no_list():
    fields = _fields({"process_args": "String"} | JSON)

    converted = _where(fields, {"a1": "+x"}, product="linux", service="auditd")

    assert "_json.`process.args`, 'Array(Nullable(String))')[2]" in converted.condition


def test_a_target_the_source_lacks_leaves_the_standard_place():
    fields = RuleFields(
        {"network_direction": "String"} | JSON,
        standard="sigma",
        steps=SHIPPED.get_map("sigma").sigma,
        mapped={"Initiated": "gone"},
        own={"Initiated": "gone"},
        places={"Initiated": "network_direction"},
    )

    assert fields["Initiated"].text == "`network_direction`"
