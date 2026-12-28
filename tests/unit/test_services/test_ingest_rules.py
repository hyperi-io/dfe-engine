#  Project:      dfe-engine
#  File:         tests/unit/test_services/test_ingest_rules.py
#  Purpose:      Compound Source conditions, the rule order and compatibility profiles compile
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The receiver's rule set as the sources, the order and the bound profiles compile it.

Each compiled set is also evaluated with scalo.rules under the CEL Fast profile the
receiver compiles with, so a golden that looks right but routes wrong fails here,
and its rule block is walked against dfe-receiver's own config schema at the
pinned release. Records carry Elastic's ``data_stream.dataset``, the identifier a
source routes on.
"""

import json
import re
from dataclasses import replace
from typing import Any

import pytest
from dfe_schemas.compat import load_compat_profile
from pydantic import ValidationError
from scalo.logger import logger
from scalo.rules import CompileOptions
from scalo.rules import RuleSet as ScaloRuleSet

from dfe_engine.ingest.models import CompatProfile, IngestRules, RuleOrder
from dfe_engine.services.source_routing import (
    MAX_SOURCE_ROWS,
    RECEIVER_RULES_PROFILE,
    CompiledRules,
    MatchTooWideError,
    compile_ingest_rules,
    match_rows,
)
from dfe_engine.source.catalogue import write_request_for
from dfe_engine.source.models import (
    CatalogueIntake,
    CompatBinding,
    Source,
    SourceMatch,
    source_from_write,
)
from tests.support.config_schema import definitions, type_mismatches, unread_keys
from tests.support.producer_contract import DFE_RECEIVER, producer_file
from tests.unit.test_source.factories import make_source_catalogue

LEGACY = "dfe-legacy-2x"
ELASTIC = "elastic-agent"


def _source(name: str, **body: Any) -> Source:
    return Source.model_validate({"source": name, **body})


def _catalogue_source(
    entry: str, *, intake: CatalogueIntake | None = "hyperi_agent", name: str | None = None
) -> Source:
    """The source a create from a catalogue entry stores."""
    write = write_request_for(
        entry=make_source_catalogue().entry(name=entry), intake=intake, name=name
    )
    return source_from_write(write, source_name=name or entry)


def _mac_header(facility: str, msgid: str) -> dict[str, Any]:
    """An edge-integration-macos syslog line as the receiver reads it, its JSON body still text."""
    return {
        "_source": "syslog",
        "appname": "hyperi-audit",
        "facility": facility,
        "hostname": "mac01",
        "message": '{"time":"2026-01-02T03:04:05Z","host":"mac01"}',
        "msgid": msgid,
    }


def _mac_event(**changes: Any) -> dict[str, Any]:
    """An Endpoint Security event as edge-integration-macos posts it, less each key set to None."""
    event = {
        "time": "2026-01-02T03:04:05Z",
        "host": "mac01",
        "key": "example_key_1",
        "event": "exec",
        "Image": "/usr/bin/true",
        "pid": 4211,
        "seq": 90211,
        "schema_version": 1,
    }
    return {key: value for key, value in (event | changes).items() if value is not None}


_LINUX_SYSMON = (
    '<Event><System><Provider Name="Linux-Sysmon" Guid="{ff032593-a8d3-4f13-b0d6-01fc615a0f97}"/>'
    "<EventID>1</EventID></System></Event>"
)

# Some releases write the namespace.
_NAMESPACED_SYSMON = _LINUX_SYSMON.replace(
    "<Event>", '<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">'
)

_WINDOWS_SYSMON = _LINUX_SYSMON.replace("Linux-Sysmon", "Microsoft-Windows-Sysmon").replace(
    "</Event>",
    '<EventData><Data Name="CommandLine">find "Linux-Sysmon"</Data></EventData></Event>',
)

# As a file rsyslog wrote it to holds it.
_SYSMON_LINE = f"Jan  2 03:04:05 web1 sysmon: {_LINUX_SYSMON}"


def _agent_over_syslog(**body: str) -> dict[str, Any]:
    """A hyperi-agent record as the receiver reads it off syslog, still one JSON text."""
    held = {"id": "0a1b", "source": {"type": "file", "name": "audit"}, "event": body}
    record = json.dumps(held, separators=(",", ":"))
    return {"_source": "syslog", "appname": "hyperi-agent", "message": record}


def _dataset(value: str, **extra: Any) -> dict[str, Any]:
    return {"field": "data_stream.dataset", "value": value, **extra}


def _shipped(profile_id: str) -> CompatProfile:
    return CompatProfile.model_validate(load_compat_profile(profile_id))


def _ingest(
    *defaults: CompatBinding,
    order: RuleOrder | None = None,
    profiles: tuple[CompatProfile, ...] | None = None,
) -> IngestRules:
    held = profiles if profiles is not None else (_shipped(LEGACY), _shipped(ELASTIC))
    return IngestRules(
        order=order or RuleOrder(),
        profiles={profile.id: profile for profile in held},
        defaults=defaults,
    )


def _compile(*sources: Source, ingest: IngestRules | None = None) -> CompiledRules:
    return compile_ingest_rules(sources, ingest or IngestRules())


def _dumped(compiled: CompiledRules) -> dict[str, Any]:
    return compiled.rule_set.model_dump(mode="json", exclude_defaults=True)


def _rows(compiled: CompiledRules) -> list[dict[str, Any]]:
    return _dumped(compiled)["rules"]


def _route(compiled: CompiledRules, record: dict[str, Any]) -> dict[str, str | None]:
    """The ``_source`` and ``_org_id`` scalo.rules assigns *record*, as the receiver evaluates it."""
    rules = ScaloRuleSet.compile(_dumped(compiled), CompileOptions(profile=RECEIVER_RULES_PROFILE))
    outcome = rules.evaluate(record)
    return {target: outcome.value(target) for target in ("_source", "_org_id")}


def _ids(compiled: CompiledRules, target: str) -> list[str]:
    return [block.id for block in compiled.blocks[target]]


def _row(rule_id: str, match: dict[str, Any], label: str) -> dict[str, Any]:
    return {"id": rule_id, "match": match, "set": {"_source": {"value": label}}}


def _test(value: str, **extra: Any) -> dict[str, Any]:
    return {"field": "data_stream.dataset", "op": "equals", "value": value, **extra}


# ---------------------------------------------------------------------------
# Compound conditions
# ---------------------------------------------------------------------------


class TestCompoundMatch:
    def test_all_compiles_to_one_row(self):
        source = _source(
            "cisco-ios",
            match={
                "all": [_dataset("cisco_ios.log"), {"field": "agent.type", "value": "filebeat"}]
            },
        )
        assert _rows(_compile(source)) == [
            _row(
                "source.cisco-ios",
                {
                    "all": [
                        _test("cisco_ios.log"),
                        {"field": "agent.type", "op": "equals", "value": "filebeat"},
                    ]
                },
                "cisco-ios",
            )
        ]

    def test_each_any_branch_is_a_row_in_declared_order(self):
        source = _source(
            "cisco-meraki",
            match={"any": [_dataset("cisco_meraki.log"), _dataset("cisco_meraki.events")]},
        )
        assert _rows(_compile(source)) == [
            _row("source.cisco-meraki.1", _test("cisco_meraki.log"), "cisco-meraki"),
            _row("source.cisco-meraki.2", _test("cisco_meraki.events"), "cisco-meraki"),
        ]

    @pytest.mark.parametrize(("operator", "inverted"), [("equals", True), ("not_equals", False)])
    def test_a_negated_test_inverts_the_receiver_test(self, operator, inverted):
        source = _source(
            "x", match={"field": "agent.type", "operator": operator, "value": "a", "negate": True}
        )
        [row] = _rows(_compile(source))
        assert row["match"].get("negate", False) is inverted

    def test_a_negated_all_stays_one_row(self):
        source = _source("x", match={"negate": True, "all": [_dataset("a.log"), _dataset("b.log")]})
        assert _rows(_compile(source)) == [
            _row("source.x", {"all": [_test("a.log"), _test("b.log")], "negate": True}, "x")
        ]

    def test_a_negated_any_is_one_row_of_negated_tests(self):
        source = _source("x", match={"negate": True, "any": [_dataset("a.log"), _dataset("b.log")]})
        assert _rows(_compile(source)) == [
            _row(
                "source.x",
                {"all": [_test("a.log", negate=True), _test("b.log", negate=True)]},
                "x",
            )
        ]

    def test_an_any_inside_an_all_repeats_the_rest_per_branch(self):
        source = _source(
            "x",
            match={
                "all": [
                    {"field": "agent.type", "value": "filebeat"},
                    {"any": [_dataset("a.log"), _dataset("b.log")]},
                ]
            },
        )
        agent = {"field": "agent.type", "op": "equals", "value": "filebeat"}
        assert _rows(_compile(source)) == [
            _row("source.x.1", {"all": [agent, _test("a.log")]}, "x"),
            _row("source.x.2", {"all": [agent, _test("b.log")]}, "x"),
        ]

    def test_a_negated_all_holding_an_any_follows_de_morgan(self):
        # not (a and (b or c)) is (not a) or (not b and not c).
        source = _source(
            "x",
            match={
                "negate": True,
                "all": [_dataset("a.log"), {"any": [_dataset("b.log"), _dataset("c.log")]}],
            },
        )
        assert [row["match"] for row in _rows(_compile(source))] == [
            _test("a.log", negate=True),
            {"all": [_test("b.log", negate=True), _test("c.log", negate=True)]},
        ]

    def test_when_is_one_row_carrying_the_condition(self):
        when = "data_stream.dataset == 'okta.system' && agent.type == 'filebeat'"
        assert _rows(_compile(_source("okta", when=when))) == [
            {"id": "source.okta", "when": when, "set": {"_source": {"value": "okta"}}}
        ]

    def test_a_match_past_the_row_cap_is_refused(self):
        pairs = [{"any": [_dataset(f"{n}.a"), _dataset(f"{n}.b")]} for n in range(6)]
        with pytest.raises(MatchTooWideError, match=str(MAX_SOURCE_ROWS)):
            match_rows(SourceMatch.model_validate({"all": pairs}))

    @pytest.mark.parametrize(
        ("record", "routed"),
        [
            ({"_tags": {"hyperi": {"dataset": "macos.audit"}}, "event": {"key": "exec"}}, True),
            ({"appname": "hyperi-agent", "msgid": "macos.audit"}, True),
            ({"attributes": {"hyperi_dataset": "macos.audit"}}, True),
            ({"LogAttributes": {"hyperi_dataset": "macos.audit"}}, True),
            ({"attributes": {"hyperi_dataset": "macos.log"}}, False),
            ({"LogAttributes": {"hyperi_dataset": "macos.log"}}, False),
            ({"hyperi_dataset": "macos.audit"}, False),
            ({"_tags": {"hyperi": {"dataset": "macos.log"}}}, False),
            ({"appname": "hyperi-agent", "msgid": "macos.log"}, False),
            (_mac_header("local6", "example_key_1"), False),
            ({"appname": "sshd", "message": "macos.audit"}, False),
            # The dataset names are ours, so a sender that sets one names that dataset.
            ({"msgid": "macos.audit"}, True),
            ({"_tags": "forwarded", "msgid": "macos.audit"}, True),
            ({"_tags": ["forwarded"], "msgid": "macos.audit"}, True),
            ({"_tags": {"site": "syd"}, "msgid": "macos.audit"}, True),
            ({"_tags": "macos.audit"}, False),
            ({"_tags.hyperi.dataset": "macos.audit"}, False),
            ({"msgid": "MACOS.AUDIT"}, False),
            ({"msgid": "macos.audit.v2"}, False),
            ({"msgid": "my.macos.audit"}, False),
        ],
    )
    def test_an_agent_intake_routes_on_the_dataset_however_it_is_sent(self, record, routed):
        expected = "macos-audit" if routed else None
        assert _route(_compile(_catalogue_source("macos-audit")), record)["_source"] == expected

    @pytest.mark.parametrize("other", ["a-macos-log", "z-macos-log"])
    @pytest.mark.parametrize(
        ("tag", "msgid", "expected"),
        [
            ("macos.audit", "macos.log", "macos-audit"),
            ("macos.log", "macos.audit", "log"),
            ("macos.audit", "macos.audit", "macos-audit"),
            (None, "macos.log", "log"),
            ("okta.system", "macos.audit", None),
        ],
    )
    def test_the_tag_wins_over_the_msgid(self, other, tag, msgid, expected):
        # The names put the other source's rows before and after this one's.
        compiled = _compile(
            _catalogue_source("macos-audit"), _catalogue_source("macos-log", name=other)
        )
        record = {"msgid": msgid, **({"_tags": {"hyperi": {"dataset": tag}}} if tag else {})}
        assert _route(compiled, record)["_source"] == (other if expected == "log" else expected)

    @pytest.mark.parametrize(
        ("record", "expected"),
        [
            (_mac_header("local6", "example_key_1"), "macos-audit"),
            (_mac_header("local6", "hyperi_audit_gap"), "macos-audit"),
            (_mac_header("local5", "syslog"), "macos-log"),
            (_mac_header("local5", "hyperi_syslog_loss"), "macos-log"),
            (_mac_event(), "macos-audit"),
            ({"key": "hyperi_audit_gap", "after": 9}, "macos-audit"),
            ({"key": "hyperi_audit_restart", "after": 9}, "macos-audit"),
            ({"key": "hyperi_audit_status"}, "macos-audit"),
            ({"key": "syslog", "pid": 0, "uid": 0, "message": "panic"}, "macos-log"),
            ({"key": "hyperi_syslog_loss", "pid": 0, "uid": 0}, "macos-log"),
            # Other senders that share some of the fields.
            (_mac_event(Image="C:\\Windows\\System32\\cmd.exe"), None),
            (_mac_event(Image=None), None),
            (_mac_event(seq=None), None),
            (_mac_event(schema_version=None), None),
            ({"time": "t", "host": "web1", "key": "order-7", "event": "paid", "seq": 1}, None),
            ({"appname": "auditd", "facility": "local6"}, None),
            ({"appname": "hyperi-audit", "facility": "user"}, None),
            ({"appname": "hyperi-agent", "msgid": "macos.audit", "facility": "local6"}, None),
            ({"_tags": {"hyperi": {"dataset": "macos.audit"}}}, None),
            ({"time": "t", "host": "web1", "event": {"a": 1}, "sourcetype": "x"}, None),
            ({"key": "syslog", "value": "x"}, None),
            ({"key": "syslog", "uid": 0}, None),
        ],
    )
    def test_the_mac_is_known_by_the_fields_it_sends(self, record, expected):
        compiled = _compile(
            *(
                _catalogue_source(entry, intake="edge_integration_macos")
                for entry in ("macos-audit", "macos-log")
            )
        )
        assert _route(compiled, record)["_source"] == expected

    @pytest.mark.parametrize("node", ["", "node=web1 "])
    @pytest.mark.parametrize(
        "place",
        [
            lambda text: {"appname": "hyperi-auditd", "message": text},
            # rsyslog can send the tag with no colon, so it stays in the message.
            lambda text: {"facility": "local0", "message": f"auditd {text}"},
            lambda text: {"log": text},
            lambda text: {"body": text, "severity_text": "INFO"},
            lambda text: {"Body": text, "LogAttributes": {"log.file.name": "audit.log"}},
            lambda text: {"event": {"message": text}, "source": {"type": "file"}},
            lambda text: _agent_over_syslog(message=text),
        ],
    )
    def test_an_audit_line_is_known_wherever_a_sender_puts_it(self, place, node):
        line = f"{node}type=EXECVE msg=audit(1642723501.123:1001): argc=1"
        compiled = _compile(_catalogue_source("linux-endpoint", intake="edge_integration_linux"))
        assert _route(compiled, place(line))["_source"] == "linux-endpoint"

    @pytest.mark.parametrize(
        ("record", "routed"),
        [
            ({"message": _LINUX_SYSMON}, True),
            ({"log": _LINUX_SYSMON}, True),
            ({"body": _LINUX_SYSMON}, True),
            ({"Body": _LINUX_SYSMON, "LogAttributes": {"log.file.name": "sysmon"}}, True),
            ({"event": {"message": _LINUX_SYSMON}, "source": {"type": "file"}}, True),
            ({"log": {"file": {"path": "/var/log/sysmon.log"}}, "message": _SYSMON_LINE}, True),
            ({"event": {"path": "/var/log/sysmon.log", "message": _SYSMON_LINE}}, True),
            (_agent_over_syslog(message=_LINUX_SYSMON), True),
            ({"message": _NAMESPACED_SYSMON}, True),
            ({"log": _NAMESPACED_SYSMON}, True),
            ({"body": _NAMESPACED_SYSMON}, True),
            ({"event": {"message": _NAMESPACED_SYSMON}, "source": {"type": "file"}}, True),
            (_agent_over_syslog(message=_NAMESPACED_SYSMON), True),
            # A Windows event that has the provider's name in a value.
            ({"message": _WINDOWS_SYSMON}, False),
            ({"log": _WINDOWS_SYSMON}, False),
            ({"body": _WINDOWS_SYSMON}, False),
            ({"event": {"message": _WINDOWS_SYSMON}, "source": {"type": "file"}}, False),
            ({"Body": _WINDOWS_SYSMON, "LogAttributes": {"log.file.name": "sysmon"}}, False),
            ({"event": {"_TRANSPORT": "audit"}}, True),
            ({"event": {"MESSAGE": _LINUX_SYSMON}}, True),
            ({"winlog": {"channel": "Linux-Sysmon/Operational"}}, True),
            ({"auditd": {"log": {"record_type": "SYSCALL"}}}, True),
            ({"auditd": {"message_type": "syscall"}}, True),
            # A command line, a login name or a field that holds the same words.
            ({"message": "Process Command Line: cmd /c rem type= msg=audit("}, False),
            ({"appname": "sshd", "message": "Invalid user type= msg=audit( from 192.0.2.1"}, False),
            ({"message": f"Invalid user {_LINUX_SYSMON}"}, False),
            (_agent_over_syslog(command='"message":"type= msg=audit('), False),
            ({"message": _LINUX_SYSMON, "key": "syslog", "uid": 0}, False),
            ({"body": _LINUX_SYSMON, "attributes": {"hyperi_dataset": "macos.log"}}, False),
            ({"Body": _LINUX_SYSMON, "LogAttributes": {"hyperi_dataset": "windows.dns"}}, False),
            ({"event": {"message": _LINUX_SYSMON}, "source": {"type": "macos_syslog"}}, False),
            ({"message": _SYSMON_LINE}, False),
            ({"appname": "auditd", "message": "The audit daemon is exiting."}, False),
            ({"message": "type=notice disk full"}, False),
        ],
    )
    def test_a_linux_record_is_known_by_what_it_holds(self, record, routed):
        compiled = _compile(_catalogue_source("linux-endpoint", intake="edge_integration_linux"))
        assert _route(compiled, record)["_source"] == ("linux-endpoint" if routed else None)

    @pytest.mark.parametrize("dataset", ["linux.auditd", "linux.sysmon"])
    @pytest.mark.parametrize(
        "place",
        [
            lambda dataset: {"_tags": {"hyperi": {"dataset": dataset}}},
            lambda dataset: {"attributes": {"hyperi_dataset": dataset}},
            lambda dataset: {"LogAttributes": {"hyperi_dataset": dataset}},
            lambda dataset: {"appname": "hyperi-agent", "msgid": dataset},
        ],
    )
    def test_the_widest_entry_takes_the_agents_datasets_too(self, place, dataset):
        compiled = _compile(_catalogue_source("linux-endpoint", intake=None))
        assert _route(compiled, place(dataset))["_source"] == "linux-endpoint"
        assert _route(compiled, place("linux.dns"))["_source"] is None

    @pytest.mark.parametrize(
        ("record", "routed"),
        [
            ({"_tags": {"hyperi": {"dataset": "macos.audit"}}}, True),
            ({"msgid": "macos.audit"}, True),
            ({"data_stream": {"dataset": "macos.audit"}}, True),
            ({"event": {"dataset": "macos.audit"}}, True),
            (_mac_header("local6", "example_key_1"), True),
            ({"System": "<Event>"}, True),
            ({"_source": "studio-macs"}, True),
            ({"_source": "macos-audit"}, False),
            ({"event": {"dataset": "macos.log"}}, False),
        ],
    )
    def test_a_source_made_with_no_intake_takes_every_one(self, record, routed):
        entry = make_source_catalogue().entry(name="macos-audit")
        match = entry.request.match
        assert match is not None
        shipped = SourceMatch(any=[*match.any, SourceMatch(field="System", operator="exists")])
        entry = replace(
            entry,
            intakes=(
                "receiver",
                "windows_event",
                "edge_integration_macos",
                "hyperi_agent",
                "beats",
            ),
            request=entry.request.model_copy(update={"match": shipped}),
        )
        write = write_request_for(entry=entry, name="studio-macs")
        assert write.from_catalogue_intake is None
        assert write.match is not None
        # The two intakes that share the entry's own match test each field once.
        assert len(write.match.any) == len(shipped.any) + 7
        compiled = _compile(source_from_write(write, source_name="studio-macs"))
        assert _route(compiled, record)["_source"] == ("studio-macs" if routed else None)

    @pytest.mark.parametrize(
        ("intake", "record", "routed"),
        [
            ("hyperi_agent", {"_tags": {"hyperi": {"dataset": "macos.audit"}}}, True),
            ("hyperi_agent", {"_tags": {"hyperi": {"dataset": "macos.log"}}}, True),
            ("hyperi_agent", {"msgid": "macos.log"}, True),
            ("hyperi_agent", {"attributes": {"hyperi_dataset": "macos.audit"}}, True),
            ("hyperi_agent", {"LogAttributes": {"hyperi_dataset": "macos.log"}}, True),
            ("hyperi_agent", {"LogAttributes": {"hyperi_dataset": "x.y"}}, False),
            ("hyperi_agent", {"message": "macos.log"}, False),
            (
                "hyperi_agent",
                {"_tags": {"hyperi": {"dataset": "x.y"}}, "msgid": "macos.log"},
                False,
            ),
            # The entry's name is no dataset once it lists some.
            ("hyperi_agent", {"_tags": {"hyperi": {"dataset": "endpoint.macos"}}}, False),
            ("beats", {"data_stream": {"dataset": "macos.audit"}}, True),
            ("beats", {"event": {"dataset": "macos.log"}}, True),
            ("beats", {"event": {"dataset": "endpoint.macos"}}, False),
        ],
    )
    def test_one_source_takes_every_dataset_its_entry_lists(self, intake, record, routed):
        entry = replace(
            make_source_catalogue().entry(name="macos-audit"),
            data_stream="macos",
            datasets=("macos.audit", "macos.log"),
            intakes=("beats", "hyperi_agent"),
            package="endpoint",
        )
        source = source_from_write(
            write_request_for(entry=entry, intake=intake), source_name="macos-audit"
        )
        assert _route(_compile(source), record)["_source"] == ("macos-audit" if routed else None)

    def test_the_rows_route_the_records_they_describe(self):
        compiled = _compile(
            _source(
                "cisco-ios",
                match={
                    "all": [_dataset("cisco_ios.log"), {"field": "agent.type", "value": "filebeat"}]
                },
            ),
            _source(
                "cisco-meraki",
                match={"any": [_dataset("cisco_meraki.log"), _dataset("cisco_meraki.events")]},
            ),
            _source(
                "umbrella",
                match={
                    "all": [
                        {
                            "field": "data_stream.dataset",
                            "operator": "starts_with",
                            "value": "cisco_umbrella.",
                        },
                        {"field": "agent.type", "value": "winlogbeat", "negate": True},
                    ]
                },
            ),
            _source(
                "okta", when="data_stream.dataset == 'okta.system' && agent.type == 'filebeat'"
            ),
        )

        def routed(dataset: str, agent: str) -> str | None:
            record = {"data_stream": {"dataset": dataset}, "agent": {"type": agent}}
            return _route(compiled, record)["_source"]

        assert routed("cisco_ios.log", "filebeat") == "cisco-ios"
        assert routed("cisco_ios.log", "winlogbeat") is None
        assert routed("cisco_meraki.log", "filebeat") == "cisco-meraki"
        assert routed("cisco_meraki.events", "winlogbeat") == "cisco-meraki"
        assert routed("cisco_umbrella.dns", "filebeat") == "umbrella"
        assert routed("cisco_umbrella.dns", "winlogbeat") is None
        assert routed("okta.system", "filebeat") == "okta"
        assert routed("okta.system", "winlogbeat") is None

    def test_the_rule_block_is_one_the_receiver_reads(self):
        schema = json.loads(producer_file(DFE_RECEIVER, "docs/config-schema.json").text)
        compiled = _compile(
            _source("a", match={"negate": True, "any": [_dataset("a.log"), _dataset("b.log")]}),
            _source("b", when="data_stream.dataset == 'b.log'"),
            _source(
                "c",
                match=_dataset("c.log"),
                aliases={LEGACY: ["auth"]},
                compat_profiles=[{"profile": LEGACY}],
            ),
            ingest=_ingest(),
        )
        config = {"rules": _dumped(compiled)}
        defs = definitions(schema)
        assert unread_keys(config, schema, defs) == []
        assert type_mismatches(config, schema, defs) == []


# ---------------------------------------------------------------------------
# Compatibility profiles
# ---------------------------------------------------------------------------


class TestCompatProfiles:
    def _legacy_pair(self) -> tuple[Source, Source]:
        return (
            _source("syslog", match=_dataset("system.syslog"), aliases={LEGACY: ["syslog-2x"]}),
            _source(
                "auth",
                match=_dataset("system.auth"),
                aliases={LEGACY: ["auth-2x", "authentication"]},
            ),
        )

    def test_a_bound_profile_expands_to_rows_held_to_its_sources(self):
        compiled = _compile(*self._legacy_pair(), ingest=_ingest(CompatBinding(profile=LEGACY)))

        def org(row: str, field: str, label: str) -> dict[str, Any]:
            placeholders = [
                {"field": field, "op": "exists"},
                {"field": field, "op": "equals", "value": "unknown", "negate": True},
                {"field": field, "op": "equals", "value": "dfesystem", "negate": True},
            ]
            return {
                "id": f"compat.{LEGACY}.{row}.{label}",
                "match": {
                    "all": [
                        {"field": "_source", "op": "equals", "value": label},
                        {"all": placeholders},
                    ]
                },
                "set": {"_org_id": {"from": field}},
            }

        assert _dumped(compiled) == {
            "targets": ["_source", "_org_id"],
            "lookups": {
                f"compat.{LEGACY}.aliases": {
                    "auth-2x": "auth",
                    "authentication": "auth",
                    "syslog-2x": "syslog",
                }
            },
            "rules": [
                _row("source.auth", _test("system.auth"), "auth"),
                _row("source.syslog", _test("system.syslog"), "syslog"),
                {
                    "id": f"compat.{LEGACY}.category",
                    "set": {
                        "_source": {
                            "from": "tags.event.category",
                            "lookup": f"compat.{LEGACY}.aliases",
                        }
                    },
                },
                org("org-tags", "tags.event.org_id", "auth"),
                org("org-tags", "tags.event.org_id", "syslog"),
                org("org-flat", "org_id", "auth"),
                org("org-flat", "org_id", "syslog"),
            ],
        }
        assert _ids(compiled, "_source") == [
            "source.auth",
            "source.syslog",
            f"compat.{LEGACY}",
            "default",
        ]
        assert _ids(compiled, "_org_id") == [f"compat.{LEGACY}", "default"]

    def test_the_profile_rows_route_a_2x_record_to_its_source_and_org(self):
        compiled = _compile(*self._legacy_pair(), ingest=_ingest(CompatBinding(profile=LEGACY)))

        def routed(category: str, org_id: str) -> dict[str, str | None]:
            return _route(compiled, {"tags": {"event": {"category": category, "org_id": org_id}}})

        assert routed("authentication", "acme") == {"_source": "auth", "_org_id": "acme"}
        assert routed("syslog-2x", "acme") == {"_source": "syslog", "_org_id": "acme"}
        # A 2.1 placeholder is no tenant, and an unaliased category is no source.
        assert routed("authentication", "unknown") == {"_source": "auth", "_org_id": None}
        assert routed("firewall", "acme") == {"_source": None, "_org_id": None}

    def test_an_opt_in_row_compiles_only_for_the_source_that_opts_in(self):
        compiled = _compile(
            _source(
                "cisco-ios",
                match={"field": "event.module", "value": "cisco_ios"},
                aliases={ELASTIC: ["cisco_ios.log"]},
                compat_profiles=[{"profile": ELASTIC, "opt_in": ["org-namespace"]}],
            ),
            _source(
                "cisco-asa",
                match={"field": "event.module", "value": "cisco_asa"},
                aliases={ELASTIC: ["cisco_asa.log"]},
                compat_profiles=[{"profile": ELASTIC}],
            ),
            ingest=_ingest(),
        )
        org_rows = [row["id"] for row in _rows(compiled) if "_org_id" in row["set"]]
        assert org_rows == [f"compat.{ELASTIC}.org-namespace.cisco-ios"]

        def routed(dataset: str) -> dict[str, str | None]:
            return _route(compiled, {"data_stream": {"dataset": dataset, "namespace": "acme"}})

        assert routed("cisco_ios.log") == {"_source": "cisco-ios", "_org_id": "acme"}
        assert routed("cisco_asa.log") == {"_source": "cisco-asa", "_org_id": None}

    def test_an_empty_list_binds_no_profile_whatever_the_deployment_binds(self):
        compiled = _compile(
            _source("auth", match=_dataset("system.auth"), compat_profiles=[]),
            ingest=_ingest(CompatBinding(profile=LEGACY)),
        )
        assert [row["id"] for row in _rows(compiled)] == ["source.auth"]

    def test_no_bound_profile_compiles_no_lookup(self):
        compiled = _compile(_source("auth", match=_dataset("system.auth")), ingest=_ingest())
        assert "lookups" not in _dumped(compiled)

    def test_two_versions_of_one_profile_skip_it_loudly(self):
        doc = load_compat_profile(LEGACY)
        doc["versions"]["1.1.0"] = {**doc["versions"]["1.0.0"], "type": "addition"}
        both = CompatProfile.model_validate(doc)
        captured: list[str] = []
        handler = logger.add(captured.append, level="WARNING")
        try:
            compiled = _compile(
                _source(
                    "a",
                    match=_dataset("a.log"),
                    compat_profiles=[{"profile": LEGACY, "version": "1.0.0"}],
                ),
                _source(
                    "b",
                    match=_dataset("b.log"),
                    compat_profiles=[{"profile": LEGACY, "version": "1.1.0"}],
                ),
                ingest=_ingest(profiles=(both,)),
            )
        finally:
            logger.remove(handler)
        assert [row["id"] for row in _rows(compiled)] == ["source.a", "source.b"]
        assert any("one version per deployment" in message for message in captured)

    def test_a_block_the_receiver_refuses_is_left_out_and_still_listed(self):
        doc = load_compat_profile(LEGACY)
        doc["id"] = "regex-org"
        doc["resource_type"] = "custom"
        doc["versions"]["1.0.0"]["rules"] = [
            {"id": "org", "when": 'org_id.matches("^a")', "set": {"_org_id": {"from": "org_id"}}}
        ]
        doc["versions"]["1.0.0"]["lookups"] = {}
        refused = CompatProfile.model_validate(doc)
        compiled = _compile(
            _source("a", match=_dataset("a.log"), compat_profiles=[{"profile": "regex-org"}]),
            ingest=_ingest(profiles=(refused,)),
        )
        assert [row["id"] for row in _rows(compiled)] == ["source.a"]
        assert compiled.dropped == ("compat.regex-org",)
        assert _ids(compiled, "_org_id") == ["compat.regex-org", "default"]
        assert any("matches()" in warning for warning in compiled.warnings["compat.regex-org"])


def _mutated(change) -> dict[str, Any]:
    """The shipped legacy profile with *change* applied to its one version."""
    doc = load_compat_profile(LEGACY)
    change(doc["versions"]["1.0.0"])
    return doc


class TestProfileRowsAreChecked:
    """A profile version the receiver's rule compile could never read is refused at load."""

    @pytest.mark.parametrize(
        ("change", "finding"),
        [
            pytest.param(
                lambda v: v["rules"].append(dict(v["rules"][0])),
                "ids are unique",
                id="row-id-twice",
            ),
            pytest.param(
                lambda v: v["rules"][0].update(when="true", match={"field": "a", "op": "exists"}),
                "has both `match` and `when`",
                id="match-and-when",
            ),
            pytest.param(
                lambda v: v["rules"][0]["set"].update({"_org_id": {"value": "x"}}),
                "a row sets exactly one",
                id="two-targets",
            ),
            pytest.param(
                lambda v: v.update(targets=["_source"], rules=[v["rules"][0], _org_row()]),
                "is not one of the set's targets",
                id="target-not-listed",
            ),
            pytest.param(
                lambda v: v.update(targets=["_source", "_source"]),
                "is listed twice",
                id="target-twice",
            ),
            pytest.param(
                lambda v: v["lookups"]["aliases"].update({"auth": ""}),
                "empty text",
                id="empty-lookup-value",
            ),
            pytest.param(
                lambda v: v["rules"][0].update(id="Category.One"),
                "lower-case words joined by hyphens",
                id="row-id-not-hyphen-words",
            ),
            pytest.param(
                lambda v: v.update(opt_in=["no-such-row"]),
                "not listed",
                id="opt-in-unknown-row",
            ),
            pytest.param(
                lambda v: v.update(opt_in=["category", "category"]),
                "twice",
                id="opt-in-twice",
            ),
        ],
    )
    def test_a_malformed_version_is_refused(self, change, finding):
        with pytest.raises(ValidationError, match=re.escape(finding)):
            CompatProfile.model_validate(_mutated(change))

    def test_the_shipped_profiles_load(self):
        assert {_shipped(LEGACY).id, _shipped(ELASTIC).id} == {LEGACY, ELASTIC}


def _org_row() -> dict[str, Any]:
    return {"id": "org", "set": {"_org_id": {"from": "org_id"}}}


# ---------------------------------------------------------------------------
# The rule order
# ---------------------------------------------------------------------------


class TestRuleOrder:
    def _three(self) -> tuple[Source, ...]:
        return (
            _source("a", match=_dataset("a.log")),
            _source("b", match=_dataset("b.log")),
            _source(
                "c",
                match=_dataset("c.log"),
                aliases={LEGACY: ["c-2x"]},
                compat_profiles=[{"profile": LEGACY}],
            ),
        )

    def test_with_no_order_sources_run_by_name_then_profiles(self):
        compiled = _compile(*self._three(), ingest=_ingest())
        assert _ids(compiled, "_source") == [
            "source.a",
            "source.b",
            "source.c",
            f"compat.{LEGACY}",
            "default",
        ]

    def test_the_stored_order_places_the_blocks(self):
        order = RuleOrder.model_validate(
            {"_source": [f"compat.{LEGACY}", "source.c", "source.b", "source.a"]}
        )
        compiled = _compile(*self._three(), ingest=_ingest(order=order))
        assert _ids(compiled, "_source") == [
            f"compat.{LEGACY}",
            "source.c",
            "source.b",
            "source.a",
            "default",
        ]
        assert [row["id"] for row in _rows(compiled)][:3] == [
            f"compat.{LEGACY}.category",
            "source.c",
            "source.b",
        ]

    def test_a_block_the_order_leaves_out_runs_after_the_ones_it_names(self):
        order = RuleOrder.model_validate({"_source": ["source.b", "source.gone"]})
        compiled = _compile(*self._three(), ingest=_ingest(order=order))
        assert _ids(compiled, "_source") == [
            "source.b",
            "source.a",
            "source.c",
            f"compat.{LEGACY}",
            "default",
        ]

    def test_first_match_follows_the_order(self):
        both = _dataset("shared.log")
        first = _source("first", match={"all": [both]})
        second = _source("second", match={"any": [both]})
        record = {"data_stream": {"dataset": "shared.log"}}
        by_name = _compile(first, second)
        reordered = _compile(
            first,
            second,
            ingest=IngestRules(order=RuleOrder.model_validate({"_source": ["source.second"]})),
        )
        assert _route(by_name, record)["_source"] == "first"
        assert _route(reordered, record)["_source"] == "second"


# ---------------------------------------------------------------------------
# Shadow warnings
# ---------------------------------------------------------------------------


class TestShadowWarnings:
    def test_an_earlier_exists_on_the_field_shadows_a_later_test_on_it(self):
        compiled = _compile(
            _source("a", match={"field": "agent.type", "operator": "exists"}),
            _source("b", match={"field": "agent.type", "value": "filebeat"}),
        )
        [warning] = compiled.warnings["source.b"]
        assert warning.startswith('source.b: never fires: row "source.a"')
        assert "source.a" not in compiled.warnings

    def test_an_identical_condition_later_is_shadowed(self):
        order = RuleOrder.model_validate({"_source": ["source.b", "source.a"]})
        compiled = _compile(
            _source("a", match={"all": [_dataset("x.log")]}),
            _source("b", match=_dataset("x.log")),
            ingest=IngestRules(order=order),
        )
        [warning] = compiled.warnings["source.a"]
        assert warning.startswith('source.a: never fires: row "source.b"')

    def test_a_narrower_test_first_shadows_nothing(self):
        compiled = _compile(
            _source("a", match={"field": "agent.type", "value": "filebeat"}),
            _source("b", match={"field": "agent.type", "operator": "exists"}),
        )
        assert compiled.warnings == {}

    def test_a_lookup_row_shadows_nothing(self):
        # A lookup misses on an unknown key, so the rows after it still fire.
        order = RuleOrder.model_validate({"_source": [f"compat.{LEGACY}", "source.b"]})
        compiled = _compile(
            _source(
                "a",
                match=_dataset("a.log"),
                aliases={LEGACY: ["a-2x"]},
                compat_profiles=[{"profile": LEGACY}],
            ),
            _source("b", match={"field": "tags.event.category", "value": "b"}),
            ingest=_ingest(order=order),
        )
        assert "source.b" not in compiled.warnings
