#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_endpoint_sources.py
#  Purpose:      A SigmaHQ Core rule reads typed columns on an endpoint source, never _json
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Every field a Core rule reads from an endpoint source has a column on its table."""

import json
from pathlib import Path

import dfe_schemas
import pytest
from scalo.rules import CompileOptions, RuleSet
from sigma.collection import SigmaCollection
from sigma.rule import SigmaLogSource, SigmaRule

import dfe_engine
from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.ingest.models import IngestRules, RuleOrder
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2
from dfe_engine.services.source_routing import (
    MAX_SOURCE_ROWS,
    RECEIVER_RULES_PROFILE,
    compile_ingest_rules,
    match_rows,
)
from dfe_engine.sigma.condition import rule_condition
from dfe_engine.sigma.plain_sql import write_condition
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.sigma.source_mapper import rule_fields
from dfe_engine.source.models import Source, SourceWriteRequest, source_from_write
from dfe_engine.yaml_utils import yaml_load

SOURCES = Path(dfe_engine.__file__).parent / "packs" / "xdr" / "sources"
CORE = yaml_load(Path(__file__).parents[2] / "fixtures" / "sigma" / "core-fields.yaml")

# pySigma splits a hash field by algorithm, so it needs a value it can split. ECS says
# Initiated in other words, which only a whole value turns into. The others are values an ECS
# event has lost, which the source rebuilds.
VALUES = {
    "Hashes": "IMPHASH=" + "0" * 31 + "1",
    "Hash": "MD5=" + "0" * 31 + "1",
    "Details": "DWORD (0x00000001)",
    "User": "AUTHORI",
    "ParentUser": "AUTHORI",
    "Initiated": "true",
}

# A bare keyword searches the whole event, and no one column holds that.
KEYWORDS = {
    "linux": {None, "auditd", "clamav", "guacamole", "syslog"},
    "macos": set(),
    "windows": {
        None,
        "application",
        "microsoft-servicebus-client",
        "msexchange-management",
        "sysmon_status",
        "system",
    },
}


def _source(path: Path) -> Source:
    """The source that the POST body in *path* creates."""
    body = yaml_load(path)
    # A catalogue entry says where it came from, which is no part of the body.
    body.pop("catalogue", None)
    return source_from_write(
        SourceWriteRequest.model_validate(body), source_name=body.get("source", path.stem)
    )


def _rule_fields(name: str, default_standard: str = "ecs") -> RuleFields:
    source = _source(SOURCES / f"{name}.yaml")
    builder = SchemaBuilderV2(schemas_base_dir=dfe_schemas.schemas_root())
    return rule_fields(
        source,
        column_types={
            column.name: builder.column_type(column)
            for column in builder.load_columns_for_source_version(source)
        },
        field_maps=FieldMapRegistry(""),
        default_standard=default_standard,
    )


@pytest.mark.parametrize("name", sorted(CORE))
def test_no_core_rule_reads_the_json_column(name: str):
    fields = _rule_fields(name)
    from_json: dict[str, int] = {}
    for read in CORE[name]:
        logsource = read["logsource"]
        kind = logsource.get("category") or logsource.get("service")
        for field, rules in read["fields"].items():
            if not field:
                assert kind in KEYWORDS[name]
                continue
            test = {field: VALUES[field]} if field in VALUES else {f"{field}|contains": "1"}
            rule = {
                "title": "t",
                "logsource": logsource,
                "detection": {"s": test, "condition": "s"},
            }
            (parsed,) = SigmaCollection.from_yaml(json.dumps(rule)).rules
            assert isinstance(parsed, SigmaRule)
            renaming = fields.renaming(parsed.logsource)
            sql = write_condition(rule_condition(parsed, renaming), fields)
            if "_json" in sql:
                from_json[f"{field} ({kind})"] = rules
    assert not from_json, f"Core rules reading _json on {name}, by field: {from_json}"


@pytest.mark.parametrize("default_standard", ["ocsf", "cim"])
@pytest.mark.parametrize("name", sorted(CORE))
def test_a_rule_reads_ecs_columns_whatever_the_deployment_maps_to(name: str, default_standard: str):
    rule = {
        "title": "t",
        "logsource": {"category": "process_creation", "product": name},
        "detection": {"s": {"Image|endswith": "/x"}, "condition": "s"},
    }
    (parsed,) = SigmaCollection.from_yaml(json.dumps(rule)).rules
    assert isinstance(parsed, SigmaRule)
    fields = _rule_fields(name, default_standard)
    sql = write_condition(rule_condition(parsed, fields.renaming(parsed.logsource)), fields)
    assert "process_executable" in sql


# The Sigma fields a source keeps outside winlog.event_data.
OTHER_COLUMNS = {
    "type": "auditd_log_record_types",
    "name": "auditd_log_names",
    "ParentUser": "process_parent_user",
    "CommandLine": "process_command_line",
    "SourceIsIpv6": "source_is_ipv6",
}


@pytest.mark.parametrize("name", sorted(CORE))
def test_each_mapped_field_has_its_own_column(name: str):
    (view,) = yaml_load(SOURCES / f"{name}.yaml")["views"]
    mapped = view.get("custom_mappings", {})
    fields = _rule_fields(name)
    assert mapped == {
        field: OTHER_COLUMNS.get(field, f"winlog_event_data_{field}") for field in mapped
    }
    assert [column for column in mapped.values() if column not in fields] == []


def test_an_auditd_rule_reads_the_audit_records_alone():
    fields = _rule_fields("linux")
    test, left_out = fields.log_source(SigmaLogSource(product="linux", service="auditd"))
    only_audit = "ifNull(lower(`data_stream_dataset`) = 'auditd.log', 0)"
    assert (write_condition(test, fields), left_out) == (only_audit, set())


# The catalogue entries whose records land in one platform's table.
ENTRIES = {
    "linux": ["linux-endpoint"],
    "macos": ["macos-audit", "macos-log"],
    "windows": ["windows-forwarded"],
}
# How hyperi-agent marks a Windows event. The catalogue entry leaves the agent out.
AGENT_WINDOWS_TESTS = [
    {"field": "source.type", "operator": "equals", "value": "windows_event_log"},
    {"field": "_tags.hyperi.dataset", "operator": "starts_with", "value": "windows."},
    {
        "all": [
            {"field": "appname", "operator": "equals", "value": "hyperi-agent"},
            {"field": "msgid", "operator": "starts_with", "value": "windows."},
        ]
    },
    {"field": "attributes.hyperi_dataset", "operator": "starts_with", "value": "windows."},
    {"field": "LogAttributes.hyperi_dataset", "operator": "starts_with", "value": "windows."},
]
# A platform whose records hold no text of their own to match on, so the dataset routes them.
BY_DATASET = {"macos"}


def _agent_tests(dataset: str) -> list[dict]:
    """How hyperi-agent names a dataset: a tag, the syslog message id with no tag, or over OTLP."""
    tag = "_tags.hyperi.dataset"
    return [
        {"field": tag, "operator": "equals", "value": dataset},
        {
            "all": [
                {"field": "msgid", "operator": "equals", "value": dataset},
                {"field": tag, "operator": "exists", "negate": True},
            ]
        },
        *(
            {"field": f"{attributes}.hyperi_dataset", "operator": "equals", "value": dataset}
            for attributes in ("attributes", "LogAttributes")
        ),
    ]


def _neither(field: str, datasets: list[str]) -> dict:
    """The field holds one of the datasets, in one receiver row where an ``any`` is one each."""
    tests = [{"field": field, "operator": "not_equals", "value": name} for name in datasets]
    return {"all": tests, "negate": True}


def _agent_tests_in_one_row(datasets: list[str]) -> list[dict]:
    """The same names for a source that takes several datasets."""
    agent = {"field": "appname", "operator": "equals", "value": "hyperi-agent"}
    return [
        _neither("_tags.hyperi.dataset", datasets),
        _neither("attributes.hyperi_dataset", datasets),
        _neither("LogAttributes.hyperi_dataset", datasets),
        {"all": [agent, _neither("msgid", datasets)]},
    ]


AGENT_DATASETS = {
    "_tags.hyperi.dataset",
    "msgid",
    "attributes.hyperi_dataset",
    "LogAttributes.hyperi_dataset",
}


# Where hyperi-agent names the dataset of a record whose text is in each field.
DATASET_FIELDS = {
    "message": "msgid",
    "body": "attributes.hyperi_dataset",
    "Body": "LogAttributes.hyperi_dataset",
    "event.message": "_tags.hyperi.dataset",
}


def test_each_linux_text_match_leaves_out_another_platforms_dataset():
    """The text alone would take a record the agent names a Windows or macOS dataset for."""
    missing = []
    for test in yaml_load(SOURCES / "linux.yaml")["match"]["any"]:
        parts = test.get("all", [test])
        # A file's own path says which platform wrote it.
        if any(part.get("field", "").endswith(".path") for part in parts):
            continue
        texts = {p["field"] for p in parts if p.get("operator") == "includes"}
        for text in texts & DATASET_FIELDS.keys():
            for platform in ("windows.", "macos."):
                guard = {
                    "field": DATASET_FIELDS[text],
                    "operator": "starts_with",
                    "value": platform,
                    "negate": True,
                }
                if guard not in parts:
                    missing.append((text, platform))
    assert missing == []


def _unguarded(test: dict) -> dict:
    """A text test without the parts that leave out a record hyperi-agent names a dataset for."""
    if "all" not in test or test.get("negate"):
        return test
    guards = [p for p in test["all"] if p.get("negate") and p.get("field") in AGENT_DATASETS]
    return {"all": [part for part in test["all"] if part not in guards]}


@pytest.mark.parametrize("name", sorted(ENTRIES))
def test_the_match_is_the_catalogue_entries(name: str):
    """A field changed in the pack or in the catalogue alone sends records to the wrong table."""
    catalogue = Path(dfe_schemas.schemas_root()) / "catalogue"
    entries = [yaml_load(next(catalogue.rglob(f"{entry}.yaml"))) for entry in ENTRIES[name]]
    expected: list[dict] = []
    for entry in entries:
        block = entry["catalogue"]
        if name in BY_DATASET:
            expected += _agent_tests(f"{block['package']}.{block['data_stream']}")
        elif name == "linux":
            expected += _agent_tests_in_one_row(block["datasets"])
        else:
            expected += AGENT_WINDOWS_TESTS
        expected += entry["match"]["any"]
    match = yaml_load(SOURCES / f"{name}.yaml")["match"]
    shipped, wanted = ([_unguarded(test) for test in tests] for tests in (match["any"], expected))
    assert sorted(shipped, key=str) == sorted(wanted, key=str)


AUDIT = "type=SYSCALL msg=audit(1767323045.562:1006): arch=c000003e syscall=59 success=yes"
SYSMON = '<Event><System><Provider Name="Linux-Sysmon" Guid="{0}"/></System></Event>'
AGENT_WINDOWS = {"source": {"type": "windows_event_log"}, "event": {"system": {"event_id": 1}}}
WINDOWS_ID = {"msgid": "windows.security"}
AGENT_FILE = {"source": {"type": "file", "name": "default"}}
AGENT_JOURNAL = {"source": {"type": "journal", "name": "default"}}
AGENT_AUDIT = AGENT_FILE | {"event": {"message": f"node=web01.example {AUDIT}"}}
LINUX_CHANNEL = "Linux-Sysmon/Operational"
# Some collectors add the namespace that Windows writes.
NAMESPACE = '<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">'
SYSMON_NS = SYSMON.replace("<Event>", NAMESPACE)
WINDOWS_XML = (
    f'{NAMESPACE}<System><Provider Name="Microsoft-Windows-Security-Auditing"/></System>'
    '<EventData><Data Name="CommandLine">&lt;Provider Name="Linux-Sysmon"</Data></EventData></Event>'
)
SYSMON_FILE = "/var/log/sysmon.log"
SYSLOG_LINE = f"Jan  2 03:04:05 web01 sysmon: {SYSMON}"
MAC_EVENT = {"Image": "/bin/zsh", "event": "exec", "seq": 1, "schema_version": 1}
MAC_LOG = {"key": "syslog", "pid": 1, "uid": 0}
# Every phrase the match blocks look for. Further into a text it leaves the route alone.
LONGER = f'echo {AUDIT} {SYSMON} "message":"type= "type":"windows_event_log"'


FLUENT_BIT_XML = {"hostname": "ws01", "System": WINDOWS_XML, "Message": LONGER}
FLUENT_BIT_FIELDS = {
    "ProviderName": "Microsoft-Windows-Security-Auditing",
    "EventID": 4688,
    "EventRecordID": 5927,
    "Channel": "Security",
    "Message": LONGER,
}
OTEL_FIELDS = {
    "message": LONGER,
    "event_id": {"id": 4688, "qualifiers": 0},
    "channel": "Security",
    "record_id": 5927,
}
NXLOG_FIELDS = {
    "SourceModuleType": "im_msvistalog",
    "SourceName": "Microsoft-Windows-Security-Auditing",
    "EventID": 4688,
    "Channel": "Security",
    "Message": LONGER,
}
APP_XML = '<Event id="7"><Source>billing</Source></Event>'
APP_XML_NS = '<Event xmlns="urn:billing"><Ref>http://schemas.microsoft.com/win/</Ref></Event>'


def _otlp(body: str | dict) -> dict:
    """An OTLP log in the receiver's default mode, which writes a map as JSON text."""
    text = body if isinstance(body, str) else json.dumps(body, separators=(",", ":"))
    return {"Timestamp": "2026-01-02 03:04:05", "Body": text, "LogAttributes": {}}


def _over_syslog(record: dict) -> dict:
    return {"appname": "hyperi-agent", "message": json.dumps(record, separators=(",", ":"))}


def _agent_forms(dataset: str, kind: str, event: dict) -> list[dict]:
    """A record of hyperi-agent as each of its outputs sends it, OTLP in both receiver modes."""
    tags = {"hyperi": {"product": "hyperi-agent", "dataset": dataset}}
    record = {"_tags": tags, "source": {"type": kind, "name": "default"}, "event": event}
    text = event.get("message") or event.get("MESSAGE") or json.dumps(event)
    attributes = {"hyperi_product": "hyperi-agent", "hyperi_dataset": dataset}
    return [
        record,
        _over_syslog(record) | {"msgid": dataset},
        {"body": text, "attributes": attributes},
        {"Body": text, "LogAttributes": attributes},
    ]


EVENT_LOG = "windows_event_log"
# The dataset, the type of source, the event and where every form of the record goes.
AGENT_RECORDS = [
    ("windows.security", EVENT_LOG, {"message": "An account was logged on."}, "windows"),
    ("windows.other", EVENT_LOG, {"message": AUDIT}, "windows"),
    ("windows.application", EVENT_LOG, {"message": SYSMON}, "windows"),
    ("linux.auditd", "file", {"message": AUDIT}, "linux"),
    ("linux.auditd", "journal", {"MESSAGE": "SYSCALL arch=c000003e"}, "linux"),
    ("linux.sysmon", "journal", {"MESSAGE": SYSMON}, "linux"),
    ("custom.file", "file", {"message": AUDIT}, "linux"),
    ("custom.file", "file", {"message": SYSMON_NS}, "linux"),
    ("custom.file", "file", {"message": "started"}, None),
    ("linux.auth", "file", {"message": f"sshd: Invalid user {LONGER}"}, None),
    ("macos.audit", "macos", {"event": "exec"}, "macos"),
    ("macos.log", "macos", {"message": AUDIT}, "macos"),
    ("macos.log", "macos", {"message": SYSMON}, "macos"),
    ("macos.log", "macos", {"message": WINDOWS_XML}, "macos"),
    # A site can name the dataset of a file of its own.
    ("macos.log", "file", {"message": AUDIT}, "macos"),
    ("macos.log", "file", {"message": SYSMON}, "macos"),
    ("windows.application", "file", {"message": AUDIT}, "windows"),
    ("windows.application", "file", {"message": SYSMON}, "windows"),
    ("windows.dns", "file", {"message": "query"}, "windows"),
    *(
        (dataset, kind, {"message": text}, source)
        for dataset, kind, source in (
            ("macos.log", "macos", "macos"),
            ("windows.application", EVENT_LOG, "windows"),
            ("linux.auth", "file", None),
        )
        for text in (
            '{"channel":"HyperI-Compliance"}',
            '{"Channel":"HyperI-Compliance"}',
            "<Event ><Channel>HyperI-Compliance</Channel></Event>",
            '{"record_id":7,"event_id":{"id":2},"channel":"email"}',
        )
    ),
]


# One line per platform as recorded in the public hyperi-io/sample-data corpora, host and
# account names replaced, each in the envelope its shipper puts round it.
RECORDED_AUDITD = (
    "auditd type=SYSCALL msg=audit(1642723501.123:1001): arch=c000003e syscall=59 "
    'success=yes exit=0 comm="id" exe="/usr/bin/id" key="T1033"'
)
RECORDED_SECURITY_4688 = (
    "<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'><System>"
    "<Provider Name='Microsoft-Windows-Security-Auditing'/><EventID>4688</EventID>"
    "<Channel>Security</Channel><Computer>ws01.example</Computer></System><EventData>"
    "<Data Name='SubjectUserName'>WS01$</Data>"
    "<Data Name='NewProcessName'>C:\\Windows\\System32\\cmd.exe</Data></EventData></Event>"
)
RECORDED_UNIFIED_LOG = {
    "eventType": "logEvent",
    "messageType": "Default",
    "processID": 943,
    "userID": 0,
    "eventMessage": "Too many groups requested (2147483647).",
}
RECORDED = [
    pytest.param({"appname": "auditd", "message": RECORDED_AUDITD}, "linux", id="recorded-linux"),
    pytest.param({"EventXML": RECORDED_SECURITY_4688}, "windows", id="recorded-windows"),
    pytest.param(
        {"msgid": "macos.log", "message": json.dumps(RECORDED_UNIFIED_LOG)},
        "macos",
        id="recorded-macos",
    ),
]


@pytest.mark.parametrize(
    ("record", "source"),
    [
        ({"agent": {"type": "winlogbeat"}, "winlog": {"event_id": 4688}}, "windows"),
        ({"input": {"type": "winlog"}, "winlog": {"event_id": "4688"}}, "windows"),
        ({"winlog": {"event_id": "1", "channel": "Security"}}, "windows"),
        (AGENT_WINDOWS, "windows"),
        (_over_syslog(AGENT_WINDOWS) | WINDOWS_ID, "windows"),
        (_over_syslog(AGENT_FILE | {"event": {"was": AGENT_WINDOWS["source"]}}), None),
        ({"winlog": {"event_id": 4688}, "message": LONGER}, "windows"),
        (AGENT_WINDOWS | {"event": {"message": LONGER}}, "windows"),
        (_over_syslog(AGENT_WINDOWS | {"event": {"message": LONGER}}) | WINDOWS_ID, "windows"),
        ({"winlog": {"event_id": 100}, "message": AUDIT}, "windows"),
        ({"winlog": {"event_id": 100}, "message": SYSMON}, "windows"),
        (AGENT_WINDOWS | {"event": {"message": AUDIT}}, "windows"),
        (_over_syslog(AGENT_WINDOWS | {"event": {"message": AUDIT}}) | WINDOWS_ID, "windows"),
        (
            AGENT_JOURNAL | {"event": {"_TRANSPORT": "audit", "MESSAGE": "SYSCALL arch=c000003e"}},
            "linux",
        ),
        (AGENT_JOURNAL | {"event": {"_TRANSPORT": "syslog", "MESSAGE": SYSMON}}, "linux"),
        (AGENT_JOURNAL | {"event": {"_TRANSPORT": "syslog", "MESSAGE": LONGER}}, None),
        (AGENT_JOURNAL | {"event": {"_TRANSPORT": "kernel", "MESSAGE": "started"}}, None),
        (MAC_EVENT | {"CommandLine": LONGER}, "macos"),
        (MAC_LOG | {"message": LONGER}, "macos"),
        (MAC_LOG | {"message": AUDIT}, "macos"),
        (MAC_LOG | {"message": SYSMON}, "macos"),
        ({"appname": "hyperi-audit", "facility": "local5", "message": AUDIT}, "macos"),
        ({"appname": "hyperi-audit", "facility": "local5", "message": SYSMON}, "macos"),
        ({"appname": "hyperi-audit", "facility": "local5", "message": LONGER}, "macos"),
        ({"message": AUDIT, "data_stream": {"dataset": "auditd.log"}}, "linux"),
        ({"message": AUDIT, "log": {"file": {"path": "/var/log/audit/audit.log"}}}, "linux"),
        ({"appname": "audispd", "facility": "user", "message": f"node=web01 {AUDIT}"}, "linux"),
        ({"appname": "", "facility": "local0", "message": f"auditd {AUDIT}"}, "linux"),
        ({"log": AUDIT}, "linux"),
        ({"body": AUDIT}, "linux"),
        (AGENT_AUDIT, "linux"),
        (_over_syslog(AGENT_AUDIT), "linux"),
        ({"auditd": {"message_type": "syscall", "data": {}}}, "linux"),
        ({"auditd": {"log": {"record_type": "SYSCALL"}}}, "linux"),
        ({"message": f"{AUDIT} exe={LONGER}"}, "linux"),
        (_over_syslog(AGENT_FILE | {"event": {"message": f"{AUDIT} exe={LONGER}"}}), "linux"),
        ({"appname": "sysmon", "message": SYSMON}, "linux"),
        (AGENT_FILE | {"event": {"message": SYSMON}}, "linux"),
        (_over_syslog(AGENT_FILE | {"event": {"message": SYSMON}}), "linux"),
        ({"message": SYSMON_NS}, "linux"),
        ({"log": SYSMON_NS}, "linux"),
        ({"body": SYSMON_NS}, "linux"),
        (AGENT_FILE | {"event": {"message": SYSMON_NS}}, "linux"),
        (_over_syslog(AGENT_FILE | {"event": {"message": SYSMON_NS}}), "linux"),
        ({"log": {"file": {"path": SYSMON_FILE}}, "message": f"x: {SYSMON_NS}"}, "linux"),
        (_otlp(AUDIT), "linux"),
        (_otlp(f"node=web01 {AUDIT} exe={LONGER}"), "linux"),
        (_otlp(SYSMON), "linux"),
        (_otlp(SYSMON_NS), "linux"),
        (FLUENT_BIT_XML, "windows"),
        ({"body": FLUENT_BIT_XML}, "windows"),
        (_otlp(FLUENT_BIT_XML), "windows"),
        (FLUENT_BIT_FIELDS, "windows"),
        ({"body": FLUENT_BIT_FIELDS}, "windows"),
        (_otlp(FLUENT_BIT_FIELDS), "windows"),
        ({"body": OTEL_FIELDS}, "windows"),
        (_otlp(OTEL_FIELDS), "windows"),
        (_otlp(dict(reversed(OTEL_FIELDS.items()))), "windows"),
        ({"body": WINDOWS_XML}, "windows"),
        (_otlp(WINDOWS_XML), "windows"),
        ({"message": WINDOWS_XML}, None),
        ({"body": WINDOWS_XML.replace('"', "'", 2)}, "windows"),
        (NXLOG_FIELDS, "windows"),
        ({"EventXML": WINDOWS_XML, "SourceModuleType": "im_msvistalog"}, "windows"),
        ({"EventXML": SYSMON_NS}, None),
        ({"EventXML": APP_XML}, None),
        (NXLOG_FIELDS | {"SourceModuleType": "im_file"}, None),
        ({"message": json.dumps(NXLOG_FIELDS)}, None),
        ({"body": APP_XML}, None),
        ({"body": APP_XML_NS}, None),
        (_otlp(APP_XML_NS), None),
        (_otlp(APP_XML), None),
        ({"System": APP_XML}, None),
        (_otlp(LONGER), None),
        (_otlp(f"app: saw {WINDOWS_XML}"), None),
        ({"Body": AUDIT}, None),
        ({"Body": WINDOWS_XML}, None),
        *(
            (_otlp({"level": "info", "text": json.dumps(quoted, separators=(",", ":"))}), None)
            for quoted in (FLUENT_BIT_XML, FLUENT_BIT_FIELDS, OTEL_FIELDS)
        ),
        *(
            (form, source)
            for dataset, kind, event, source in AGENT_RECORDS
            for form in _agent_forms(dataset, kind, event)
        ),
        ({"log": {"file": {"path": SYSMON_FILE}}, "message": SYSLOG_LINE}, "linux"),
        ({"event": {"path": SYSMON_FILE, "message": SYSLOG_LINE}}, "linux"),
        ({"winlog": {"channel": LINUX_CHANNEL, "event_id": "1"}}, "linux"),
        ({"appname": "sshd", "message": f"Invalid user {LONGER} from 192.0.2.1"}, None),
        ({"message": "started", "log": {"level": "info"}}, None),
        ({"message": "type=traffic subtype=forward srcip=192.0.2.1"}, None),
        ({"message": f"Jan  2 03:04:05 web01 audispd: {AUDIT}"}, None),
        *RECORDED,
    ],
)
def test_a_record_reaches_its_platform_whoever_ships_it(record: dict, source: str | None):
    names = [path.stem for path in sorted(SOURCES.glob("*.yaml"))]
    sources = [_source(SOURCES / f"{name}.yaml") for name in names]
    # An operator can put the sources in any order, so no record here may match two of them.
    routes = set()
    for order in (names, names[::-1]):
        ingest = IngestRules(order=RuleOrder(source=[f"source.{name}" for name in order]))
        routes.add(_receiver(sources, ingest).evaluate(record).value("_source"))
    assert routes == {source}


def _receiver(sources: list[Source], ingest: IngestRules) -> RuleSet:
    """The receiver's compiled rules for *sources*."""
    compiled = compile_ingest_rules(sources, ingest).rule_set
    return RuleSet.compile(
        compiled.model_dump(mode="json", exclude_defaults=True),
        CompileOptions(profile=RECEIVER_RULES_PROFILE),
    )


# Records of hyperi-agent's public compliance cases and product example at v0.6.0.
COMPLIANCE = json.loads(
    (Path(__file__).parents[2] / "fixtures" / "compliance" / "records.json").read_text()
)


def _line(record: dict) -> str:
    return json.dumps(record, separators=(",", ":"))


FAILED = COMPLIANCE["failed"]
AGENT_REPORT = {
    "_tags": {"hyperi": {"product": "hyperi-agent", "dataset": "hyperi.compliance"}},
    "source": {"type": "agent", "name": "checks"},
    "event": FAILED,
}
COMPLIANCE_XML = (
    f"{NAMESPACE}<System><Provider Name='HyperI-Compliance'/><EventID>2003</EventID>"
    "<Channel>HyperI-Compliance</Channel></System>"
    f"<EventData><Data>{_line(FAILED)}</Data></EventData></Event>"
)
COMPLIANCE_CHANNEL_XML = "<Channel>HyperI-Compliance</Channel>"
CHANNEL_FIELDS = {"Channel": "HyperI-Compliance", "EventRecordID": 5, "ProviderName": "HyperI"}
OTEL_CHANNEL = {"channel": "HyperI-Compliance", "record_id": 5, "event_id": {"id": 2003}}
AGENT_CHANNEL = {
    "_tags": {"hyperi": {"product": "hyperi-agent", "dataset": "windows.other"}},
    "source": {"type": EVENT_LOG, "name": "default"},
    "event": {
        "system": {"channel": "HyperI-Compliance", "event_id": 2003},
        "data": [_line(FAILED)],
    },
}
# Each route's line, as its shipper sends it.
COMPLIANCE_LINES = [
    pytest.param(AGENT_REPORT, id="agent-https"),
    pytest.param(_over_syslog(AGENT_REPORT) | {"msgid": "hyperi.compliance"}, id="agent-syslog"),
    pytest.param(
        _over_syslog({"event": FAILED}) | {"msgid": "hyperi.compliance"},
        id="agent-syslog-without-tags",
    ),
    pytest.param(
        {"body": FAILED["message"], "attributes": {"hyperi_dataset": "hyperi.compliance"}},
        id="agent-otlp-structured",
    ),
    pytest.param(
        {"Body": FAILED["message"], "LogAttributes": {"hyperi_dataset": "hyperi.compliance"}},
        id="agent-otlp",
    ),
    pytest.param(FAILED, id="https-check"),
    pytest.param(COMPLIANCE["product"], id="https-product"),
    pytest.param(
        {"appname": "hyperi-tls", "facility": "local6", "msgid": "-", "message": _line(FAILED)},
        id="linux-syslog",
    ),
    pytest.param(
        {
            "appname": "hyperi-audit",
            "facility": "local6",
            "msgid": "hyperi_report",
            "message": _line(FAILED),
        },
        id="macos-syslog",
    ),
    pytest.param(
        {
            "winlog": {
                "channel": "HyperI-Compliance",
                "event_id": "2003",
                "event_data": {"param1": _line(FAILED)},
            }
        },
        id="winlogbeat",
    ),
    pytest.param(
        {
            "message": COMPLIANCE_XML,
            "winlog": {"channel": "HyperI-Compliance", "event_id": "2003", "record_id": "5"},
        },
        id="forwarded-to-the-receiver",
    ),
    pytest.param(AGENT_CHANNEL, id="agent-reads-the-channel"),
    pytest.param(
        _over_syslog(AGENT_CHANNEL) | {"msgid": "windows.other"},
        id="agent-reads-the-channel-syslog",
    ),
    *(
        pytest.param(record, id=f"agent-reads-the-channel-{form}")
        for form, record in {
            "autoparsed": {
                "appname": "hyperi-agent",
                "msgid": "windows.hyperi_compliance",
                "json": AGENT_CHANNEL,
            },
            "otlp": {
                "Body": "A TLS check failed.",
                "LogAttributes": {"hyperi_dataset": "windows.hyperi_compliance"},
            },
            "otlp-structured": {
                "body": "A TLS check failed.",
                "attributes": {"hyperi_dataset": "windows.hyperi_compliance"},
            },
        }.items()
    ),
    pytest.param({"System": COMPLIANCE_XML}, id="fluent-bit-xml"),
    pytest.param({"body": {"System": COMPLIANCE_XML}}, id="fluent-bit-xml-over-otlp"),
    pytest.param({"body": COMPLIANCE_XML}, id="otel-xml"),
    pytest.param({"EventXML": COMPLIANCE_XML}, id="nxlog-xml"),
    pytest.param(CHANNEL_FIELDS, id="fluent-bit-fields"),
    pytest.param({"body": CHANNEL_FIELDS}, id="fluent-bit-fields-over-otlp"),
    pytest.param({"body": OTEL_CHANNEL}, id="otel-fields"),
    pytest.param(_otlp(COMPLIANCE_XML), id="otlp-text-xml"),
    # Windows renders its XML with single quotes.
    pytest.param(
        _otlp({"System": COMPLIANCE_XML.replace(NAMESPACE, NAMESPACE.replace('"', "'"))}),
        id="otlp-text-fluent-bit-xml",
    ),
    pytest.param(_otlp(CHANNEL_FIELDS), id="otlp-text-fluent-fields"),
    pytest.param(_otlp(OTEL_CHANNEL), id="otlp-text-otel-fields"),
]


@pytest.mark.parametrize("record", COMPLIANCE_LINES)
def test_a_compliance_record_goes_to_its_own_source(record: dict):
    """The platform sources match some of these too, so the order by name decides."""
    catalogue = Path(dfe_schemas.schemas_root()) / "catalogue"
    # The catalogue's source takes every Windows channel.
    sources = [
        *(_source(path) for path in SOURCES.glob("*.yaml")),
        _source(next(catalogue.rglob("windows-forwarded.yaml"))),
    ]

    assert _receiver(sources, IngestRules()).evaluate(record).value("_source") == "compliance"


def _quoting_windows_event(body: str, attributes: str, quoted: str) -> dict:
    """hyperi-agent's OTLP form of a Windows event whose rendered message quotes *quoted*."""
    return {
        body: f"Process created. Command line: findstr {quoted}",
        attributes: {"hyperi_dataset": "windows.security"},
    }


@pytest.mark.parametrize(
    ("record", "source"),
    [
        ({"appname": "hyperi-audit", "facility": "local6", "msgid": "-"}, "macos"),
        ({"winlog": {"channel": "Security", "event_id": "4625"}}, "windows"),
        ({"message": "hyperi-tls: {}", "appname": "sshd"}, None),
        (FAILED | {"metadata": {"product": {"vendor_name": "Acme", "name": "scan"}}}, None),
        (FAILED | {"class_uid": 4001}, None),
        # A record that only quotes the channel stays with its own source.
        (_otlp(f"{AUDIT} a1={COMPLIANCE_CHANNEL_XML}"), "linux"),
        (_otlp(f'{AUDIT} a1="channel":"HyperI-Compliance"'), "linux"),
        (_otlp(f'{AUDIT} a1="Channel":"HyperI-Compliance"'), "linux"),
        (_quoting_windows_event("Body", "LogAttributes", COMPLIANCE_CHANNEL_XML), "windows"),
        (
            _quoting_windows_event("Body", "LogAttributes", '"channel":"HyperI-Compliance"'),
            "windows",
        ),
        (
            _quoting_windows_event("Body", "LogAttributes", '"Channel":"HyperI-Compliance"'),
            "windows",
        ),
        (_otlp(FLUENT_BIT_XML | {"Message": COMPLIANCE_CHANNEL_XML}), "windows"),
        (
            _otlp(
                WINDOWS_XML.replace("&lt;Provider", '"channel":"HyperI-Compliance" &lt;Provider')
            ),
            "windows",
        ),
        (
            {
                "appname": "hyperi-agent",
                "msgid": "windows.security",
                "message": 'powershell -c \'"channel":"HyperI-Compliance"\'',
            },
            "windows",
        ),
        # hyperi-agent with `routing_tags` off names no dataset, over HTTPS or syslog.
        ({"source": AGENT_REPORT["source"], "event": FAILED}, None),
        (_over_syslog({"event": FAILED}) | {"msgid": "agent"}, None),
        # Over OTLP it sends a channel record's rendered message as the body, in both
        # receiver modes.
        (
            {
                "Body": "A TLS check failed.",
                "LogAttributes": {
                    "hyperi_dataset": "windows.other",
                    "event.system.channel": "HyperI-Compliance",
                },
            },
            "windows",
        ),
        (
            {
                "body": "A TLS check failed.",
                "attributes": {
                    "hyperi_dataset": "windows.other",
                    "event.system.channel": "HyperI-Compliance",
                },
            },
            "windows",
        ),
    ],
)
def test_other_records_stay_out_of_the_compliance_source(record: dict, source: str | None):
    rules = _receiver([_source(path) for path in SOURCES.glob("*.yaml")], IngestRules())

    assert rules.evaluate(record).value("_source") == source


def test_every_source_fits_in_the_receivers_rows():
    for path in SOURCES.glob("*.yaml"):
        match = _source(path).versions["1.0.0"].match
        assert match is not None
        assert len(match_rows(match)) <= MAX_SOURCE_ROWS, path.stem
