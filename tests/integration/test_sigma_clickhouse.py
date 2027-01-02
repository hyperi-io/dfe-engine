#  Project:      dfe-engine
#  File:         tests/integration/test_sigma_clickhouse.py
#  Purpose:      Real SigmaHQ rules, converted as a rule feed's pass converts them, match known rows
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""SigmaHQ rules run on real ClickHouse, over the landing table hunts read.

Each rule is converted by ``convert_detection_to_where``, the call a rule feed's pass makes. The
landed rows are Sysmon's JSON, with its own names and with Elastic's, so a rule only
matches if the generated SQL means in ClickHouse what the Sigma rule means.

The rules in ``tests/fixtures/sigma`` are SigmaHQ's, verbatim, under the Detection
Rule License 1.1.
"""

import json
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from common.hunt_files import write_hunt
from sigma.collection import SigmaCollection
from sigma.rule import SigmaRule

from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.fieldmap.remap_view import build_source_view_ddl
from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleRegistry
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.schedule import current_fire
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.sigma.batch_sql import write_batches
from dfe_engine.sigma.condition import rule_condition
from dfe_engine.sigma.convert import Converted, bind_rule, convert_detection_to_where
from dfe_engine.sigma.nodes import AllOf
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.source.models import FieldTarget
from dfe_engine.yaml_utils import yaml_dump, yaml_load

FIXTURES = Path(__file__).parent.parent / "fixtures" / "sigma"
VIEW = "main_sigma"
ELASTIC_NAMES = {
    "Image": "process.executable",
    "OriginalFileName": "process.pe.original_file_name",
    "CommandLine": "process.command_line",
    "Initiated": "network.direction",
    "DestinationIp": "destination.ip",
    "Channel": "winlog.channel",
    "EventID": "event.code",
}

SYSMON = "Microsoft-Windows-Sysmon/Operational"
PROCESS_EVENT: dict[str, str | int] = {"Channel": "Security", "EventID": 4688}
# The events each fixture's log source means, which every row takes.
LOG_SOURCE_EVENT: dict[str, dict[str, str | int]] = {
    "certutil_decode.yml": PROCESS_EVENT,
    "regini_ads.yml": PROCESS_EVENT,
    "schtasks_change.yml": PROCESS_EVENT,
    "wscript_outbound.yml": {"Channel": SYSMON, "EventID": 3},
    "replay_attack.yml": {"Channel": "Security"},
}

DECODE = "certutil.exe -decode in.b64 out.exe"
ROWS: dict[str, dict[str, str | int]] = {
    "decode_by_image": {"Image": r"C:\Windows\System32\certutil.exe", "CommandLine": DECODE},
    "decode_by_slash_flag": {
        "Image": r"C:\Windows\System32\certutil.exe",
        "CommandLine": "certutil.exe /decode in out",
    },
    "decode_image_in_capitals": {
        "Image": r"C:\WINDOWS\SYSTEM32\CERTUTIL.EXE",
        "CommandLine": "CERTUTIL.EXE -DECODE in out",
    },
    "decode_renamed_binary": {
        "Image": r"C:\temp\renamed.exe",
        "OriginalFileName": "CertUtil.exe",
        "CommandLine": DECODE,
    },
    "decode_other_binary": {"Image": r"C:\Windows\notepad.exe", "CommandLine": DECODE},
    # A number at a path other rows hold text in: |contains must not fail the query.
    "certutil_command_line_as_a_number": {
        "Image": r"C:\Windows\System32\certutil.exe",
        "CommandLine": 42,
    },
    "certutil_without_decode": {
        "Image": r"C:\Windows\System32\certutil.exe",
        "CommandLine": "certutil.exe -urlcache -f http://x/y",
    },
    "regini_stream": {"Image": r"C:\Windows\regini.exe", "CommandLine": r"regini.exe c:\a.txt:b"},
    "regini_plain": {"Image": r"C:\Windows\regini.exe", "CommandLine": r"regini.exe c:\a.txt"},
    "schtasks_change_temp": {
        "Image": r"C:\Windows\System32\schtasks.exe",
        "CommandLine": r"schtasks /Change /TN x /TR C:\Users\Public\p.exe powershell",
    },
    "schtasks_change_percent": {
        "Image": r"C:\Windows\System32\schtasks.exe",
        "CommandLine": "schtasks /Change /TN x /TR %appdata%\\a.exe cmd /c calc",
    },
    "schtasks_change_benign": {
        "Image": r"C:\Windows\System32\schtasks.exe",
        "CommandLine": r"schtasks /Change /TN x /ENABLE",
    },
    "schtasks_create": {
        "Image": r"C:\Windows\System32\schtasks.exe",
        "CommandLine": r"schtasks /Create /TN x /TR C:\Users\Public\p.exe powershell",
    },
    "script_to_public_ipv4": {
        "Image": r"C:\Windows\System32\wscript.exe",
        "Initiated": "true",
        "DestinationIp": "93.184.216.34",
    },
    "script_to_private_ipv4": {
        "Image": r"C:\Windows\System32\wscript.exe",
        "Initiated": "true",
        "DestinationIp": "10.1.2.3",
    },
    "script_to_ipv6_link_local": {
        "Image": r"C:\Windows\System32\cscript.exe",
        "Initiated": "true",
        "DestinationIp": "fe80::1",
    },
    "script_to_microsoft_range": {
        "Image": r"C:\Windows\System32\cscript.exe",
        "Initiated": "true",
        "DestinationIp": "20.1.2.3",
    },
    "script_to_a_dash": {
        "Image": r"C:\Windows\System32\wscript.exe",
        "Initiated": "true",
        "DestinationIp": "-",
    },
    "script_without_an_address": {"Image": r"C:\Windows\System32\wscript.exe", "Initiated": "true"},
    "other_binary_to_public_ipv4": {
        "Image": r"C:\Windows\System32\curl.exe",
        "Initiated": "true",
        "DestinationIp": "93.184.216.34",
    },
    "replay_attack_event": {"EventID": 4649},
    "replay_attack_event_as_text": {"EventID": "4649"},
    "other_event": {"EventID": 4624},
}

# rule fixture -> the rows it must match, and no others.
EXPECTED: dict[str, set[str]] = {
    "certutil_decode.yml": {
        "decode_by_image",
        "decode_by_slash_flag",
        "decode_image_in_capitals",
        "decode_renamed_binary",
    },
    "regini_ads.yml": {"regini_stream"},
    "schtasks_change.yml": {"schtasks_change_temp", "schtasks_change_percent"},
    "wscript_outbound.yml": {
        "script_to_public_ipv4",
        "script_to_a_dash",
        "script_without_an_address",
    },
    "replay_attack.yml": {"replay_attack_event", "replay_attack_event_as_text"},
}


# A row each fixture finds, sent again as another channel or event code than its log source's.
OUTSIDE: dict[str, tuple[str, dict[str, str | int]]] = {
    "certutil_decode.yml": ("decode_by_image", {"Channel": "Security", "EventID": 4689}),
    "regini_ads.yml": ("regini_stream", {"Channel": "Application", "EventID": 4688}),
    "schtasks_change.yml": ("schtasks_change_temp", {"Channel": SYSMON, "EventID": 5}),
    "wscript_outbound.yml": ("script_to_public_ipv4", {"Channel": SYSMON, "EventID": 22}),
    "replay_attack.yml": ("replay_attack_event", {"Channel": "System"}),
}


def _bound_rule(rule_id: str, converted: Converted, database: str) -> Rule:
    """A rule as a feed writes one, over the ``main`` table."""
    return Rule(
        rule_id=rule_id,
        name=rule_id,
        severity="high",
        source="main",
        source_db=database,
        source_table="main",
        where_clause=converted.where,
        bound_condition=converted.bound_condition,
        origin={"author": "A", "tags": ["t"]},
        original_sql="",
    )


def _where_for(fixture: str, standard: str = "sigma") -> str:
    """The WHERE condition the engine generates for a vendored rule."""
    return _converted(fixture, standard).where


def _converted(fixture: str, standard: str = "sigma") -> Converted:
    rule = SigmaCollection.from_yaml((FIXTURES / fixture).read_text(encoding="utf-8")).rules[0]
    names = FieldMapRegistry("").get_map(standard)
    fields = RuleFields(
        {"_json": "JSON"}, standard=standard, steps=names.sigma, mapped=names.mappings, own={}
    )
    return convert_detection_to_where(rule.to_dict(), fields)


def _elastic(payload: dict[str, str | int]) -> dict:
    """The event as Elastic nests it, a connection by its direction."""
    event: dict = {}
    if initiated := payload.get("Initiated"):
        payload = payload | {"Initiated": {"true": "egress", "false": "ingress"}[str(initiated)]}
    for name, value in payload.items():
        *outer, last = ELASTIC_NAMES[name].split(".")
        at = event
        for key in outer:
            at = at.setdefault(key, {})
        at[last] = value
    return event


@pytest.mark.parametrize("standard", ["sigma", "ecs"])
@pytest.mark.parametrize("fixture", sorted(EXPECTED))
def test_a_sigmahq_rule_matches_exactly_the_rows_it_describes(ch_client, dfe_db, fixture, standard):
    rows = {case: LOG_SOURCE_EVENT[fixture] | row for case, row in ROWS.items()}
    found, elsewhere = OUTSIDE[fixture]
    assert found in EXPECTED[fixture]
    rows["outside_its_log_source"] = elsewhere | ROWS[found]
    for case, payload in rows.items():
        event = _elastic(payload) if standard == "ecs" else payload
        ch_client.insert(
            f"{dfe_db}.main", [[case, json.dumps(event)]], column_names=["_org_id", "_json"]
        )
    where = _where_for(fixture, standard)

    result = ch_client.query(f"SELECT _org_id FROM `{dfe_db}`.main WHERE ({where})")

    assert {row[0] for row in result.result_rows} == EXPECTED[fixture], where


# Sysmon event code, Initiated, destination address, destination port.
CONNECTIONS = {
    "to_callback_port": (3, "true", "93.184.216.34", 4444),
    "accepted_on_callback_port": (3, "false", "93.184.216.34", 4444),
    "to_https": (3, "true", "93.184.216.34", 443),
    "to_private_address": (3, "true", "10.1.2.3", 4444),
    # A DNS lookup and a process start, matching the rule in every field it tests.
    "a_dns_event": (22, "true", "93.184.216.34", 4444),
    "a_process_event": (1, "true", "93.184.216.34", 4444),
}
# What the ECS parser writes for each event code.
LINUX_EVENTS = {
    1: {"category": ["process"], "type": ["start"]},
    3: {"category": ["network"], "type": ["start", "connection", "protocol"]},
    22: {"category": ["network"], "type": ["connection", "protocol", "info"]},
}


def _connection(standard: str, code: int, initiated: str, address: str, port: int) -> dict:
    """A connection as Sysmon for Linux writes it, or as the ECS parser does."""
    if standard == "sigma":
        sysmon = {"Channel": "Linux-Sysmon/Operational", "EventID": code, "Initiated": initiated}
        return sysmon | {"DestinationIp": address, "DestinationPort": port}
    event = _elastic({"Initiated": initiated, "DestinationIp": address})
    event["destination"]["port"] = port
    return event | {"event": LINUX_EVENTS[code]}


@pytest.mark.parametrize("standard", ["sigma", "ecs"])
def test_a_linux_rule_reads_the_direction_an_event_holds(ch_client, dfe_db, standard):
    for case, connection in CONNECTIONS.items():
        event = _connection(standard, *connection)
        ch_client.insert(
            f"{dfe_db}.main", [[case, json.dumps(event)]], column_names=["_org_id", "_json"]
        )
    where = _where_for("callback_port_linux.yml", standard)

    result = ch_client.query(f"SELECT _org_id FROM `{dfe_db}`.main WHERE ({where})")

    assert {row[0] for row in result.result_rows} == {"to_callback_port"}, where


def _signed(code: str, trusted: bool) -> dict:
    """A driver or image load as the Windows parser writes it."""
    event: dict = {"winlog": {"channel": SYSMON}, "event": {"code": code}}
    event["file"] = {"code_signature": {"trusted": trusted}}
    if code == "7":
        event["dll"] = {"code_signature": {"trusted": trusted}}
    return event


SIGNED_ROWS = {
    f"{kind}_{'signed' if trusted else 'unsigned'}": _signed(code, trusted)
    for kind, code in (("driver", "6"), ("image", "7"))
    for trusted in (True, False)
}


@pytest.mark.parametrize(
    ("category", "signed", "found"),
    [
        ("image_load", "false", "image_unsigned"),
        ("image_load", True, "image_signed"),
        ("driver_load", "false", "driver_unsigned"),
        ("driver_load", "true", "driver_signed"),
    ],
)
def test_a_signed_rule_reads_the_flag_the_windows_parser_writes(
    ch_client, dfe_db, category, signed, found
):
    for case, event in SIGNED_ROWS.items():
        ch_client.insert(
            f"{dfe_db}.main", [[case, json.dumps(event)]], column_names=["_org_id", "_json"]
        )
    names = FieldMapRegistry("").get_map("ecs")
    fields = RuleFields(
        {"_json": "JSON"}, standard="ecs", steps=names.sigma, mapped=names.mappings, own={}
    )
    rule = {
        "title": "t",
        "logsource": {"product": "windows", "category": category},
        "detection": {"selection": {"Signed": signed}, "condition": "selection"},
    }
    where = convert_detection_to_where(rule, fields).where

    result = ch_client.query(f"SELECT _org_id FROM `{dfe_db}`.main WHERE ({where})")

    assert {row[0] for row in result.result_rows} == {found}, where


def test_a_plain_value_matches_whatever_its_case(ch_client, dfe_db):
    """OriginalFileName is a plain value in certutil_decode.yml, so 'certutil.exe' must match."""
    row = {"Image": r"C:\temp\r.exe", "OriginalFileName": "certutil.exe", "CommandLine": DECODE}
    payload = PROCESS_EVENT | row
    ch_client.insert(
        f"{dfe_db}.main",
        [["lowercase_name", json.dumps(payload)]],
        column_names=["_org_id", "_json"],
    )

    result = ch_client.query(
        f"SELECT _org_id FROM `{dfe_db}`.main WHERE ({_where_for('certutil_decode.yml')})"
    )

    assert result.result_rows == [("lowercase_name",)]


AUDITD_ROWS = {
    # The transform moves an EXECVE record's arguments into process.args.
    "execve": {"auditd": {"log": {"record_type": "EXECVE"}}, "process": {"args": ["chmod", "+x"]}},
    "syscall": {"auditd": {"log": {"record_type": "SYSCALL", "a0": "chmod", "a1": "+x"}}},
    "other_order": {"process": {"args": ["+x", "chmod"]}},
    "one_argument": {"process": {"args": ["chmod"]}},
    "not_a_list": {"process": {"args": "chmod +x"}},
    "mixed_list": {"process": {"args": ["chmod", 1]}},
}


def test_an_auditd_argument_is_read_from_the_record_or_its_list(ch_client, dfe_db):
    events: dict[str, dict] = {
        case: {"event": {"dataset": "auditd.log"}} | row for case, row in AUDITD_ROWS.items()
    }
    events["another_dataset"] = AUDITD_ROWS["syscall"] | {"event": {"dataset": "system.syslog"}}
    for case, event in events.items():
        ch_client.insert(
            f"{dfe_db}.main", [[case, json.dumps(event)]], column_names=["_org_id", "_json"]
        )
    names = FieldMapRegistry("").get_map("ecs")
    fields = RuleFields(
        {"_json": "JSON"}, standard="ecs", steps=names.sigma, mapped=names.mappings, own={}
    )
    rule = {
        "title": "t",
        "logsource": {"product": "linux", "service": "auditd"},
        "detection": {"selection": {"a0": "chmod", "a1": "+x"}, "condition": "selection"},
    }
    converted = convert_detection_to_where(rule, fields)

    result = ch_client.query(f"SELECT _org_id FROM `{dfe_db}`.main WHERE ({converted.where})")

    found = {row[0] for row in result.result_rows}
    assert (found, converted.missing) == ({"execve", "syscall"}, [])


ARGUMENT_ROWS = {
    "in_the_list": {"process": {"args": ["chmod"]}},
    "in_the_record": {"auditd": {"log": {"a0": "chmod"}}},
    "in_neither": {"auditd": {"log": {"record_type": "SYSCALL"}}},
}
HELD = {"in_the_list", "in_the_record"}


@pytest.mark.parametrize("batched", [False, True], ids=["alone", "in_a_batch"])
@pytest.mark.parametrize(
    ("selection", "condition", "found"),
    [
        ({"a0": None}, "selection", {"in_neither"}),
        ({"a0|exists": False}, "selection", {"in_neither"}),
        ({"a0|exists": True}, "selection", HELD),
        ({"a0": None}, "not selection", HELD),
        ({"a0|exists": True}, "not selection", {"in_neither"}),
        ({"a0": [None, "chmod"]}, "selection", HELD | {"in_neither"}),
        ({"a0|neq": "chmod"}, "selection", {"in_neither"}),
        ({"a0": ""}, "selection", {"in_neither"}),
        ({"a0": ""}, "not selection", HELD),
        ({"a0|neq": ""}, "selection", HELD),
        ({"a0": ["", "chmod"]}, "selection", HELD | {"in_neither"}),
    ],
)
def test_an_argument_is_absent_only_where_neither_place_has_it(
    ch_client, dfe_db, selection, condition, found, batched
):
    for case, row in ARGUMENT_ROWS.items():
        event = {"event": {"dataset": "auditd.log"}} | row
        ch_client.insert(
            f"{dfe_db}.main", [[case, json.dumps(event)]], column_names=["_org_id", "_json"]
        )
    names = FieldMapRegistry("").get_map("ecs")
    fields = RuleFields(
        {"_json": "JSON"}, standard="ecs", steps=names.sigma, mapped=names.mappings, own={}
    )
    rule = {
        "title": "t",
        "logsource": {"product": "linux", "service": "auditd"},
        "detection": {"selection": selection, "condition": condition},
    }
    table = f"`{dfe_db}`.main"
    if batched:
        bound = bind_rule(rule, fields)
        done = write_batches(
            {"r": AllOf((bound.log_source, bound.condition))},
            fields,
            events=table,
            keep=["_org_id"],
            most_bytes=2**18,
        )
        [query] = done.queries
        sql = f"SELECT _org_id FROM ({query.sql})"
    else:
        where = convert_detection_to_where(rule, fields).where
        sql = f"SELECT _org_id FROM {table} WHERE ({where})"

    assert {row[0] for row in ch_client.query(sql).result_rows} == found


@pytest.mark.parametrize("batched", [False, True], ids=["alone", "in_a_batch"])
@pytest.mark.parametrize(
    ("test", "found"),
    [
        ({"parent|exists": True}, {"object", "text", "list", "blank"}),
        ({"parent|exists": False}, {"absent", "no_event"}),
        ({"parent": None}, {"absent", "no_event"}),
        ({"parent": ""}, {"absent", "no_event", "blank"}),
        ({"parent|neq": ""}, {"object", "text", "list"}),
    ],
)
def test_an_object_in_the_event_counts_as_there(ch_client, dfe_db, test, found, batched):
    events = {
        "object": {"parent": {"pid": 1}},
        "text": {"parent": "init"},
        "list": {"parent": ["a"]},
        "blank": {"parent": ""},
        "absent": {"child": 1},
    }
    ch_client.insert(f"{dfe_db}.main", [["no_event"]], column_names=["_org_id"])
    for case, event in events.items():
        ch_client.insert(
            f"{dfe_db}.main", [[case, json.dumps(event)]], column_names=["_org_id", "_json"]
        )
    fields = RuleFields({"_json": "JSON"}, standard="sigma", steps={"*": []}, mapped={}, own={})
    detection = {"selection": test, "condition": "selection"}
    rule = {"title": "t", "logsource": {"product": "x"}, "detection": detection}
    table = f"`{dfe_db}`.main"
    if batched:
        condition = rule_condition(SigmaRule.from_dict(rule))
        done = write_batches(
            {"r": condition}, fields, events=table, keep=["_org_id"], most_bytes=2**18
        )
        [query] = done.queries
        sql = f"SELECT _org_id FROM ({query.sql})"
    else:
        sql = (
            f"SELECT _org_id FROM {table} WHERE ({convert_detection_to_where(rule, fields).where})"
        )

    assert {row[0] for row in ch_client.query(sql).result_rows} == found


def test_a_rule_reads_only_its_own_paths_of_the_event(ch_client, dfe_db):
    plan = ch_client.query(
        f"EXPLAIN header = 1 SELECT count() FROM `{dfe_db}`.main "
        f"WHERE ({_where_for('certutil_decode.yml')})"
    )
    text = "\n".join(row[0] for row in plan.result_rows)

    assert "_json.CommandLine" in text
    assert not re.search(r"\b_json (JSON|Nullable\(JSON)", text), text


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        pytest.param("EventID = 4649", {"number", "text"}, id="equals"),
        pytest.param("EventID > 4000", {"number", "text"}, id="greater-than"),
        pytest.param("EventID is null", {"word", "list", "missing"}, id="unconverted-reads-null"),
    ],
)
def test_a_typed_column_reads_null_where_a_value_does_not_convert(
    ch_client, dfe_db, where, expected
):
    mappings = {"EventID": FieldTarget(json_path="EventID", type="UInt32")}
    ch_client.command(build_source_view_ddl("sigma", "main", mappings, ["_json"], db=dfe_db))
    payloads = {
        "number": {"EventID": 4649},
        "text": {"EventID": "4649"},
        "word": {"EventID": "replay"},
        "list": {"EventID": [4649]},
        "missing": {"Image": "x"},
    }
    for case, payload in payloads.items():
        ch_client.insert(
            f"{dfe_db}.main", [[case, json.dumps(payload)]], column_names=["_org_id", "_json"]
        )

    result = ch_client.query(f"SELECT _org_id FROM `{dfe_db}`.`{VIEW}` WHERE {where}")

    assert {row[0] for row in result.result_rows} == expected


def test_a_view_reads_an_absent_list_item_as_absent(ch_client, dfe_db):
    mappings = {"Second": FieldTarget(json_path="args[1]", type="String")}
    ch_client.command(build_source_view_ddl("sigma", "main", mappings, ["_json"], db=dfe_db))
    for case, args in (("two", ["a", "b"]), ("one", ["a"])):
        ch_client.insert(
            f"{dfe_db}.main",
            [[case, json.dumps({"args": args})]],
            column_names=["_org_id", "_json"],
        )

    result = ch_client.query(f"SELECT _org_id, Second FROM `{dfe_db}`.`{VIEW}` ORDER BY _org_id")

    assert result.result_rows == [("one", None), ("two", "b")]


@pytest.mark.parametrize("edited", [False, True])
def test_a_sigmahq_rule_runs_as_a_hunt_over_the_sources_table(
    ch_client, dfe_db, tmp_path, hunt_client, edited
):
    """A generated rule runs in its hunt's batch, and as its text says once someone edits it."""
    marker = f"org-{uuid.uuid4().hex[:8]}"
    hunt = f"sigma_hunt_{uuid.uuid4().hex[:8]}"
    rule = _bound_rule("certutil_decode", _converted("certutil_decode.yml"), dfe_db)
    if edited:
        rule.where_clause = "`_json`.`CommandLine`::String LIKE '%-decode %'"
    registry = RuleRegistry(rules_directory=tmp_path / "rules", writable=True, refresh_interval=0)
    registry.save(rule)
    registry.close()
    write_hunt(tmp_path / "hunts", hunt, rule.rule_id, dfe_db, source="main", customers=[marker])

    fire = current_fire(hunt, 60, int(time.time()))
    landed = datetime.fromtimestamp(fire - 1, UTC)
    for row in (ROWS["decode_by_image"], ROWS["decode_other_binary"]):
        ch_client.insert(
            f"{dfe_db}.main",
            [[landed, landed, marker, json.dumps(row | PROCESS_EVENT)]],
            column_names=["_timestamp_load", "_timestamp", "_org_id", "_json"],
        )
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")
    assert (len(specs[hunt].queries), len(specs[hunt].batches)) == (int(edited), int(not edited))
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()

    assert HuntRunner(coord, HuntWorker(hunt_client, coord), specs, cap=8).tick(fire + 1) == 1

    rows = ch_client.query(
        f"SELECT rule_id, source_table FROM `{dfe_db}`.detection WHERE hunt_name = {{h:String}}",
        parameters={"h": hunt},
    ).result_rows
    assert rows == [(rule.rule_id, "main")] * (2 if edited else 1)


@pytest.mark.parametrize("standard", ["sigma", "ecs"])
def test_a_batch_stores_the_rows_each_rules_own_statement_does(
    ch_client, hunt_client, dfe_db, tmp_path, standard
):
    """Over both channels a new process is logged to, and every other log source of the rules."""
    fire = current_fire("h", 60, int(time.time()))
    landed = datetime.fromtimestamp(fire - 1, UTC)
    sources = [*LOG_SOURCE_EVENT.values(), {"Channel": SYSMON, "EventID": 1}]
    for source in {json.dumps(source): source for source in sources}.values():
        for row in ROWS.values():
            event = _elastic(source | row) if standard == "ecs" else source | row
            ch_client.insert(
                f"{dfe_db}.main",
                [[landed, landed, "acme", json.dumps(event)]],
                column_names=["_timestamp_load", "_timestamp", "_org_id", "_json"],
            )
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    stored = {}
    for hunt in ("batched", "alone"):
        folder = tmp_path / hunt
        registry = RuleRegistry(rules_directory=folder / "rules", writable=True, refresh_interval=0)
        names = []
        for fixture in LOG_SOURCE_EVENT:
            rule = _bound_rule(Path(fixture).stem, _converted(fixture, standard), dfe_db)
            if hunt == "alone":
                rule.bound_condition = None
            registry.save(rule)
            names.append({"rule_name": rule.rule_id})
        registry.close()
        write_hunt(folder / "hunts", hunt, rule.rule_id, dfe_db, source="main", customers=["acme"])
        path = folder / "hunts" / f"{hunt}.yaml"
        yaml_dump(yaml_load(path) | {"rules": names}, path)
        spec = load_specs(folder / "hunts", rules_dir=folder / "rules")[hunt]
        assert (len(spec.queries), len(spec.batches)) == ((0, 3) if hunt == "batched" else (5, 0))
        HuntWorker(hunt_client, coord).run(spec, fire)
        columns = ch_client.query(f"SELECT * FROM `{dfe_db}`.detection LIMIT 0").column_names
        compared = ", ".join(set(columns) - {"_uuid", "hunt_name", "_timestamp_detected"})
        stored[hunt] = ch_client.query(
            f"SELECT {compared} FROM `{dfe_db}`.detection WHERE hunt_name = '{hunt}' "
            "ORDER BY rule_id, matched_uuid"
        ).result_rows

    assert len(stored["batched"]) > len(LOG_SOURCE_EVENT)
    assert stored["batched"] == stored["alone"]
    credited = [name for name in ("rule_author", "rule_tags") if name in columns]
    rows = ch_client.query(
        f"SELECT DISTINCT {', '.join(credited) or 1} FROM `{dfe_db}`.detection"
    ).result_rows
    assert not credited or rows == [("A", ["t"])]
