#  Project:      dfe-engine
#  File:         tests/integration/test_packs_ch.py
#  Purpose:      A pack installed and removed over a real ClickHouse and a real git remote
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Installing a pack creates its sources' tables, and removing it leaves them and their rows."""

import hashlib
import json
import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import dfe_schemas
import pytest

import dfe_engine
from dfe_engine.api.v1.packs import shipped_packs_directory
from dfe_engine.appmgmt import catalogue
from dfe_engine.governance.ch.bootstrap import TENANT_ISOLATION_ENV
from dfe_engine.governance.ch.models import hunt_rule_role, tenant_policy_name
from dfe_engine.governance.ch.render import render_pinned_user
from dfe_engine.hunts.hunt_target_check import DETECTION_TABLE
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2
from dfe_engine.source.deployment import SourceDeploymentStore
from dfe_engine.source.models import Source, landing_topic
from dfe_engine.yaml_utils import yaml_dump, yaml_load
from tests.integration.conftest import _resolve_tier
from tests.integration.test_governance.conftest import count_as
from tests.support.deploy_remote import remote_blobs, remote_files

# The engine's startup reconcile sweeps server-wide roles and policies.
pytestmark = pytest.mark.own_clickhouse

FIXTURES = Path(__file__).parents[1] / "fixtures" / "packs"
PACK = "demo-telco"
SHIPPED = Path(dfe_engine.__file__).parent / "packs"
OBJECTS = {
    kind: sorted(path.stem for path in (FIXTURES / PACK / kind).glob("*.yaml"))
    for kind in ("sources", "rules", "hunts")
}
FILES = {f"packs/{PACK}.yaml"} | {
    f"config/{kind}/{name}.yaml" for kind, names in OBJECTS.items() for name in names
}
HUNT = OBJECTS["hunts"][0]
# A results table of the pack's own, which only the engine's detection table has the columns of.
RESULTS = "pack_hits"


def _pushed(stack: SimpleNamespace) -> set[str]:
    """The pack's own files on the remote's branch."""
    return remote_files(stack.remote, ("packs/", *(f"config/{kind}/" for kind in OBJECTS)))


def _instances(stack: SimpleNamespace) -> set[str]:
    """The overlay of each fetcher the remote's branch deploys."""
    return remote_files(stack.remote, ("values/dfe-fetcher-",))


def _body(stack: SimpleNamespace) -> dict[str, Any]:
    return {"orgs": ["acme"], "parameters": {"bgp_org": "acme"}}


def _send(stack: SimpleNamespace, change: str, body: dict[str, Any], **query: Any) -> Any:
    return stack.client.post(
        f"/api/v1/packs/{PACK}/{change}", json=body, params=query, headers=stack.headers
    )


def _act(
    stack: SimpleNamespace, change: str, body: dict[str, Any] | None = None, **query: Any
) -> dict[str, Any]:
    reply = _send(stack, change, body or {}, **query)
    assert reply.status_code == 200, reply.text
    return reply.json()


@pytest.fixture
def fenced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tenant isolation on, over a ClickHouse no one else's users are on."""
    if _resolve_tier() == "cluster":
        pytest.skip("the engine's startup reconcile would drop the cluster's other org users")
    monkeypatch.setenv(TENANT_ISOLATION_ENV, "true")


@pytest.fixture
def stack(fenced: None, remote_stack: SimpleNamespace, tmp_path: Path) -> SimpleNamespace:
    """The engine over a real git remote with one org, shipping packs a test can change."""
    remote_stack.packs = tmp_path / "shipped"
    shutil.copytree(FIXTURES, remote_stack.packs)
    remote_stack.app.dependency_overrides[shipped_packs_directory] = lambda: remote_stack.packs
    remote_stack.app.state.org_registry.create("acme")
    return remote_stack


def _edit(stack: SimpleNamespace, relative: str, **changes: Any) -> None:
    path = stack.packs / PACK / relative
    yaml_dump({**yaml_load(path), **changes}, path)


def _wait(done: Callable[[], Any], what: str) -> None:
    deadline = time.monotonic() + 60
    while not done():
        assert time.monotonic() < deadline, f"{what} not done after 60 s"
        time.sleep(0.5)


def _applied(stack: SimpleNamespace) -> dict[str, bool | None]:
    pack = stack.client.get(f"/api/v1/packs/{PACK}", headers=stack.headers).json()
    return {o["name"]: o["applied"] for o in pack["objects"] if o["kind"] == "sources"}


def _wait_for_tables(stack: SimpleNamespace) -> None:
    _wait(lambda: set(_applied(stack).values()) == {True}, "tables")


def _names(ch_client: Any, statement: str, **parameters: str) -> set[tuple[Any, ...]]:
    return set(ch_client.query(statement, parameters).result_rows)


def _tables(ch_client: Any, database: str) -> set[str]:
    found = _names(
        ch_client, "SELECT name FROM system.tables WHERE database = {db:String}", db=database
    )
    return {name for (name,) in found}


def _access(ch_client: Any) -> set[tuple[Any, ...]]:
    """Every row policy and grant the server has: ``(kind, name, database, table, rest)``."""
    policies = _names(
        ch_client,
        "SELECT 'policy', short_name, database, table, "
        "toString((select_filter, is_restrictive, apply_to_list)) FROM system.row_policies",
    )
    return policies | _names(
        ch_client,
        "SELECT 'grant', ifNull(role_name, user_name), ifNull(database, ''), ifNull(table, ''), "
        "toString((access_type, column, is_partial_revoke)) FROM system.grants",
    )


def _settled(stack: SimpleNamespace) -> None:
    """Wait for the engine's own passes to have nothing left to do."""
    assert stack.app.state.merged_deploy_converge.wait_idle(60)
    assert stack.app.state.ch_rbac_reconcile.wait_idle(60)


def test_an_install_makes_the_tables_and_a_remove_leaves_them(
    stack: SimpleNamespace, ch_client: Any
) -> None:
    before = _pushed(stack)
    assert not _tables(ch_client, stack.database) & set(OBJECTS["sources"])

    installed = _act(stack, "install", _body(stack))

    assert _pushed(stack) - before == FILES
    assert installed["sources_pending"] == OBJECTS["sources"]
    for shown in stack.app.state.gitcrud.get("packs", PACK)["console"]:
        for tile in shown["doc"].get("tiles", []):
            assert f"FROM `{stack.database}`.`" in tile["config"]["sqlTemplate"]
    _wait_for_tables(stack)
    assert set(OBJECTS["sources"]) <= _tables(ch_client, stack.database)
    _wait(lambda: _instances(stack) == {"values/dfe-fetcher-bgp-updates-values.yaml"}, "fetcher")

    table = f"`{stack.database}`.`ran-kpis`"
    ch_client.insert(table, [["acme", json.dumps({"rsrp_dbm": -110})]], ["_org_id", "_json"])

    removed = _act(stack, "remove")

    assert {o["action"] for o in removed["objects"]} == {"delete"}
    assert removed["sources_removing"] == OBJECTS["sources"]
    assert _pushed(stack) == before
    gone = stack.client.get(f"/api/v1/packs/{PACK}", headers=stack.headers).json()
    assert gone["installed_version"] is None
    _settled(stack)
    store = SourceDeploymentStore.from_settings(stack.app.state.settings)
    assert not any(map(store.load_deploy_document, OBJECTS["sources"]))
    assert not _instances(stack)
    assert set(OBJECTS["sources"]) <= _tables(ch_client, stack.database)
    assert ch_client.query(f"SELECT count() FROM {table}").result_rows == [(1,)]


def test_only_a_change_that_lands_fences_a_packs_results_table(
    stack: SimpleNamespace, ch_client: Any, ch_params: dict[str, Any]
) -> None:
    database = stack.database
    # A source's deploy and the engine's own reconcile fence every table, so both are over
    # before there is one, and the update after it changes no source's table.
    _act(stack, "install", _body(stack))
    _wait_for_tables(stack)
    _settled(stack)
    ch_client.command(f"CREATE TABLE `{database}`.{RESULTS} AS `{database}`.`{DETECTION_TABLE}`")
    _edit(stack, f"hunts/{HUNT}.yaml", global_target_table_name=f"{database}.{RESULTS}")
    _edit(stack, "pack.yaml", version="1.1.0")

    before = _access(ch_client)

    _act(stack, "plan")
    _act(stack, "update", dry_run=True)
    # The last hunt is refused once the first, on the results table, has been checked.
    last = f"hunts/{OBJECTS['hunts'][-1]}.yaml"
    rules = yaml_load(stack.packs / PACK / last)["rules"]
    _edit(stack, last, rules=["no-such"])
    refused = _send(stack, "update", {})
    _edit(stack, last, rules=rules)

    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")
    assert "no-such" in refused.json()["detail"]
    _settled(stack)
    assert _access(ch_client) == before

    _act(stack, "update")
    _settled(stack)

    made = {entry[:4] for entry in _access(ch_client) - before}
    assert made == {
        ("policy", tenant_policy_name(database, RESULTS), database, RESULTS),
        ("grant", hunt_rule_role(), database, RESULTS),
    }
    results = f"`{database}`.{RESULTS}"
    ch_client.insert(results, [["acme"], ["another"]], ["_org_id"])
    # Another test's tables have another database, and its users and roles share the server.
    user, role = f"ada_{database}", f"reader_{database}"
    password = "Pack_Test_Pw_5c1e8a"  # nosec - a throwaway user on this test's own server
    hashed = hashlib.sha256(password.encode()).hexdigest()
    try:
        ch_client.command(f"CREATE ROLE `{role}`")
        ch_client.command(f"GRANT SELECT ON {results} TO `{role}`")
        for statement in render_pinned_user(user, hashed, tier_role=role, org_ids=["acme"]):
            ch_client.command(statement)
        assert count_as(ch_params, user, password, results) == 1
    finally:
        ch_client.command(f"DROP USER IF EXISTS `{user}`")
        ch_client.command(f"DROP ROLE IF EXISTS `{role}`")


def test_a_rule_clickhouse_cannot_plan_stops_an_update(
    stack: SimpleNamespace, ch_client: Any
) -> None:
    _act(stack, "install", _body(stack))
    _wait_for_tables(stack)
    rule = OBJECTS["rules"][0]
    _edit(stack, f"rules/{rule}.yaml", where_clause="noSuchFunction(_json) = 1")
    _edit(stack, "pack.yaml", version="1.1.0")

    refused = _send(stack, "update", {})

    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")
    assert f"rules/{rule}" in refused.json()["detail"]
    assert "noSuchFunction" in refused.json()["detail"]


@pytest.mark.parametrize("change", ["install", "update"])
def test_a_hunt_the_runner_could_not_run_stops_the_change(
    stack: SimpleNamespace, ch_client: Any, change: str
) -> None:
    ch_client.command(
        f"CREATE TABLE `{stack.database}`.narrow (`n` UInt8) ENGINE = MergeTree ORDER BY n"
    )
    if change == "update":
        _act(stack, "install", _body(stack))
        # Its source changes shape too, so ClickHouse can't plan the rule yet.
        for source in OBJECTS["sources"]:
            schema = yaml_load(stack.packs / PACK / "sources" / f"{source}.yaml")["schema"]
            _edit(stack, f"sources/{source}.yaml", schema={**schema, "ttl_days": 7})
        _edit(stack, "pack.yaml", version="1.1.0")
    _edit(stack, f"hunts/{HUNT}.yaml", global_target_table_name=f"{stack.database}.narrow")
    kinds = ("packs/", *(f"config/{kind}/" for kind in OBJECTS))
    before = remote_blobs(stack.remote, kinds)

    refused = _send(stack, change, _body(stack))

    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")
    assert f"hunts/{HUNT}" in refused.json()["detail"]
    assert "narrow lacks the columns" in refused.json()["detail"]
    assert remote_blobs(stack.remote, kinds) == before


def test_a_source_with_its_own_schema_and_transform_builds_its_table(
    stack: SimpleNamespace, ch_client: Any
) -> None:
    """A pack's source on a meta schema the engine already has, as those in dfe-schemas are."""
    schemas = Path(stack.app.state.settings.schemas.schemas_dir)
    (schemas / "meta" / "oven_log.yaml").write_text(
        'current: "1.0.0"\nresource_type: core\nversions:\n  "1.0.0":\n    date: "2026-01-01"\n'
        "    type: model\n    summary: An oven's log\n    columns:\n"
        "      - { name: oven_id, type: string }\n"
        "      - { name: door_open, type: boolean }\n",
        encoding="utf-8",
    )
    name = "oven-log"
    yaml_dump(
        {
            "source": name,
            "display_name": "Oven controller log",
            "header": {"type": "common-header/timeseries", "version": "1.0.4"},
            "match": {"field": "event.dataset", "operator": "equals", "value": "oven.log"},
            "schema": {"meta_schema": "meta/oven_log", "meta_schema_version": "1.0.0"},
            "transform": {"engine": "elastic", "variant": "oven_log"},
        },
        stack.packs / PACK / "sources" / f"{name}.yaml",
    )
    _edit(
        stack,
        "pack.yaml",
        needs={"apps": [{"app": "dfe-transform-elastic", "source": name}]},
    )

    _act(stack, "install", _body(stack))
    _wait_for_tables(stack)

    columns = _names(
        ch_client,
        "SELECT name FROM system.columns WHERE database = {db:String} AND table = {t:String}",
        db=stack.database,
        t=name,
    )
    assert {("oven_id",), ("door_open",), ("_org_id",)} <= columns
    source = stack.client.get(f"/api/v1/sources/{name}", headers=stack.headers).json()
    assert source["deployed_version"] == "1.0.0"

    overlay = f"dfe-transform-elastic-{name}-values"
    crud = stack.app.state.gitcrud
    _wait(lambda: overlay in crud.list("helmvars"), "the transform")
    held: Any = crud.get("helmvars", overlay)
    path = catalogue.descriptor("dfe-transform-elastic").variant_path
    for key in path.split("."):
        held = held[key]
    assert held == "oven_log"


# Events for the endpoint dashboards. The last one of each source is older than the range asked for.
_ENDPOINT_EVENTS: dict[str, list[dict[str, Any]]] = {
    "windows": [
        {"winlog_channel": "Security", "event_code": "4625", "host_name": "w1"}
        | {"winlog_event_data_TargetUserName": "bob", "source_ip": "::ffff:10.0.0.5"},
        # The same id in another log is another event.
        {"winlog_channel": "Application", "event_code": "4625", "host_name": "w2"},
        {"winlog_channel": "System", "event_code": "104", "host_name": "w2"},
        {"winlog_channel": "Security", "event_code": "4732", "host_name": "w1"}
        | {"winlog_event_data_TargetUserName": "Administrators"}
        | {"_json": {"winlog": {"event_data": {"MemberName": "-", "MemberSid": "S-1-5-21-9"}}}},
        {"winlog_channel": "Security", "event_code": "4625", "host_name": "w3", "age": 7200},
    ],
    "linux": [
        {"auditd_log_record_type": "USER_LOGIN", "event_outcome": "failure", "host_name": "l1"},
        {"auditd_log_record_type": "USER_LOGIN", "event_outcome": "success", "host_name": "l1"},
        {"auditd_log_record_type": "USER_CMD", "host_name": "l2", "user_name": "eve"}
        | {"event_outcome": "success", "process_args": ["cat", "/etc/shadow"]},
        {"auditd_log_SYSCALL": "connect", "host_name": "l1", "destination_ip": "::ffff:10.0.0.9"}
        | {"process_executable": "/usr/bin/curl"},
        # An address on any other record isn't a connection.
        {"auditd_log_record_type": "USER_AUTH", "host_name": "l1", "destination_ip": "::1"}
        | {"process_executable": "/usr/sbin/sshd"},
        {"auditd_log_record_type": "USER_CMD", "host_name": "l3", "age": 7200},
    ],
    "macos": [
        {"event_action": "exec", "process_executable": "/bin/zsh", "host_name": "m1"}
        | {"process_code_signature_signing_id": "com.apple.zsh"},
        {"event_action": "exec", "process_executable": "/tmp/x", "host_name": "m1"},
        # An Apple id that macOS doesn't vouch for.
        {"event_action": "exec", "process_executable": "/tmp/z", "host_name": "m1"}
        | {"process_code_signature_signing_id": "com.apple.z"}
        | {"_json": {"macos": {"is_platform_binary": False}}},
        {"event_action": "exec", "process_executable": "/bin/ls", "host_name": "m1"}
        | {"process_code_signature_signing_id": "ls"}
        | {"_json": {"macos": {"is_platform_binary": True}}},
        {"event_action": "create", "event_category": ["file"], "host_name": "m2"}
        | {"file_path": "/Library/LaunchDaemons/x.plist"},
        {"event_action": "exec", "process_executable": "/tmp/y", "host_name": "m3", "age": 7200},
    ],
}
# What a tile answers over them. A table's times are left out.
_TILE_ANSWERS: dict[tuple[str, str], list[tuple[Any, ...]]] = {
    ("windows", "hosts"): [(2,)],
    ("windows", "failed"): [(1,)],
    ("windows", "cleared"): [(1,)],
    ("windows", "lockouts"): [(0,)],
    ("windows", "failed-by-account"): [("bob", "10.0.0.5", 1, 1)],
    ("windows", "remote-desktop"): [],
    ("windows", "accounts"): [("w1", "Added to group", "Administrators", "S-1-5-21-9", "")],
    ("linux", "hosts"): [(2,)],
    ("linux", "failed"): [(1,)],
    ("linux", "sudo-commands"): [("l2", "eve", "cat /etc/shadow", "success")],
    ("linux", "destinations"): [("/usr/bin/curl", 1, 1, 1, "10.0.0.9")],
    ("macos", "hosts"): [(2,)],
    ("macos", "starts"): [(4,)],
    ("macos", "unsigned"): [(2,)],
    ("macos", "launch-item-files"): [("m2", "/Library/LaunchDaemons/x.plist", "create", "")],
}


def _tile_answers(
    ch_client: Any, database: str, hours: int = 1, ended: int = 0
) -> dict[tuple[str, str], list[tuple[Any, ...]]]:
    """What each tile of the pack's dashboards answers, its times left out.

    The range is the *hours* that ended *ended* hours ago.
    """
    since = f"now64(3) - INTERVAL {ended + hours} HOUR"
    until = f"now64(3) - INTERVAL {ended} HOUR"
    answers = {}
    for path in sorted((SHIPPED / "xdr" / "console" / "dashboards").glob("*.yaml")):
        for tile in yaml_load(path)["tiles"]:
            config = tile["config"]
            sql = config["sqlTemplate"]
            # What the console puts in each macro's place.
            for macro, text in {
                "${data_database}": database,
                "$__timeFilter(_timestamp)": f"_timestamp >= {since} AND _timestamp <= {until}",
                "$__timeInterval(_timestamp)": "toStartOfMinute(_timestamp)",
                "$__interval_s": "60",
                "$__fromTime": since,
                "$__toTime": until,
                "$__filters": "1 = 1",
                "$__sourceTable": f"`{database}`.`{config['source']}`",
            }.items():
                sql = sql.replace(macro, text)
            rows = ch_client.query(sql).result_rows
            answers[config["source"], tile["id"]] = [
                tuple(value for value in row if not isinstance(value, datetime)) for row in rows
            ]
    return answers


_RECORDS = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "compliance" / "records.json").read_text(
        encoding="utf-8"
    )
)
# More than 26 hours old, and still within what a range of the last hour reads back.
_LATE = {"age": 26 * 3600 + 1800}
_NO_CODE = {"status_code": None}
# Each row is an example record, the host it moves to and what differs about it. A later row
# is a later record.
_COMPLIANCE_ROWS: list[tuple[str, str | None, dict[str, Any]]] = [
    *((name, None, {}) for name in _RECORDS),
    ("profile_error_summary", None, {"status_code": "error"}),
    ("pass_summary", "db1.example", {}),
    ("failed_summary", "db1.example", {}),
    ("profile_error_summary", "app1.example", {}),
    ("failed_summary", "app1.example", {}),
    ("pass_summary", "app1.example", {}),
    ("pass_summary", "unk1.example", {"status_code": "unknown", "status_id": 0}),
    ("pass_summary", "warn1.example", {"status_code": "warn", "status_id": 2}),
    ("pass_summary", "none1.example", {"status_code": "none_apply", "status_id": 99}),
    ("pass_summary", "build", {}),
    # Scans older than the range asked for, inside and outside the day a scan stands for.
    ("pass_summary", "daily.example", {"age": 20 * 3600}),
    ("pass_summary", "stale.example", {"age": 30 * 3600}),
    ("pass_summary", "late.example", _LATE),
    ("failed_summary", "old1.example", _LATE),
    ("failed", "old2.example", _LATE),
    ("pass_summary", "two.example", {}),
    ("checks_error_summary", "two.example", _LATE),
    # Records with no status code.
    ("failed", "null1.example", _NO_CODE),
    ("failed_summary", "null1.example", _NO_CODE),
    ("profile_error_summary", "null2.example", {}),
    ("pass_summary", "null2.example", _NO_CODE),
    # One host under two spellings.
    ("profile_error_summary", "Case1.example", {}),
    ("pass_summary", "case1.example", {}),
]
# Hosts that send other events too, matched to their records by name or not at all.
_REPORTING_HOSTS = [
    "web1",
    "build.example",
    "daily.example",
    "stale.example",
    "web1.other.example",
]
_UNREPORTED = ["l1", "l2", "m1", "m2", "stale.example", "w1", "w2", "web1.other.example"]
# Hosts that send no other events and whose records are all too old.
_LAPSED = ["late.example", "old1.example", "old2.example"]
# The rows each rule matches, so every other row is one it passes over.
_RULE_MATCHES = {
    "compliance-check-failed": ["failed", "null1.example failed", "old2.example failed"],
    "compliance-check-unknown": ["unknown_severe"],
    "compliance-version-limit": ["version_limit"],
    "compliance-not-checked": [
        "Case1.example profile_error_summary",
        "app1.example profile_error_summary",
        "checks_error_summary",
        "null2.example profile_error_summary",
        "profile_error_summary",
        "profile_error_summary error",
        "two.example checks_error_summary",
        "untrusted_summary",
    ],
}
_WEB1 = "Web1.example"
_GROUPS_WANTED = "MLKEM1024, SecP384r1MLKEM1024 until 2031-12-31, secp384r1 until 2031-12-31"
_COMPLIANCE_ANSWERS: dict[str, list[tuple[Any, ...]]] = {
    "silent": [(len(_UNREPORTED) + len(_LAPSED),)],
    "failures": [("tls.groups", 3)],
    "host-state": [
        (_WEB1, "Nothing checked", 0, 0),
        ("db1.example", "Fail", 2, 0),
        ("null1.example", "Fail", 2, 0),
        ("l1", "No report", 0, 0, None),
        ("l2", "No report", 0, 0, None),
        ("late.example", "No report", 0, 0),
        ("m1", "No report", 0, 0, None),
        ("m2", "No report", 0, 0, None),
        ("old1.example", "No report", 0, 0),
        ("old2.example", "No report", 0, 0, None),
        ("stale.example", "No report", 0, 0, None),
        ("w1", "No report", 0, 0, None),
        ("w2", "No report", 0, 0, None),
        ("web1.other.example", "No report", 0, 0, None),
        ("two.example", "Partly reported", 0, 0),
        ("files1.example", "No scan", 0, 0, None),
        ("null2.example", "No scan", 0, 0),
        ("unk1.example", "Unknown", 0, 1),
        ("warn1.example", "Warning", 0, 0),
        ("app1.example", "Pass", 0, 0),
        ("build", "Pass", 0, 0),
        ("case1.example", "Pass", 0, 0),
        ("daily.example", "Pass", 0, 0),
        ("none1.example", "Nothing to check", 0, 0),
    ],
    "unchecked": [
        (_WEB1, "site.summary", "checks_error", "check 1 is not valid"),
        (_WEB1, "tls.summary", "error", "this reporter has no profile of that name"),
    ],
    # The removed check is gone, with the unknown result it had before.
    "findings": [
        (_WEB1, "site.summary", None, "checks_error", 4, None, None),
        (_WEB1, "tls.groups", "nginx", "not_allowed", 4, "x25519", _GROUPS_WANTED),
        (_WEB1, "tls.summary", None, "error", 4, None, None),
        ("db1.example", "tls.summary", None, "fail", 4, None, None),
        ("files1.example", "tls.groups", "Windows default", "version_limit", 4)
        + ("x25519, secp256r1, secp384r1", "MLKEM1024"),
        ("null1.example", "tls.groups", "nginx", "", 4, "x25519", _GROUPS_WANTED),
        ("null1.example", "tls.summary", None, "", 4, None, None),
        ("old1.example", "tls.summary", None, "No report", 4, None, None),
        ("old2.example", "tls.groups", "nginx", "No report", 4, "x25519", _GROUPS_WANTED),
        ("two.example", "site.summary", None, "No report", 4, None, None),
        (_WEB1, "site.ssh-root-login", "SSH server", "not_set", 2, "") + ("no, prohibit-password",),
        ("unk1.example", "tls.summary", None, "unknown", 1, None, None),
        ("warn1.example", "tls.summary", None, "warn", 1, None, None),
        (_WEB1, "tls.versions", "nginx", "met", 1, "", "TLSv1.3"),
        ("app1.example", "tls.summary", None, "met", 1, None, None),
        ("build", "tls.summary", None, "met", 1, None, None),
        ("case1.example", "tls.summary", None, "met", 1, None, None),
        ("daily.example", "tls.summary", None, "met", 1, None, None),
        ("late.example", "tls.summary", None, "No report", 1, None, None),
        ("none1.example", "tls.summary", None, "none_apply", 1, None, None),
        ("null2.example", "tls.summary", None, "", 1, None, None),
        ("two.example", "tls.summary", None, "met", 1, None, None),
    ],
}
# A range that ended before every record but one host's.
_PAST_ANSWERS: dict[str, list[tuple[Any, ...]]] = {
    "silent": [(0,)],
    "failures": [],
    "host-state": [("stale.example", "Pass", 0, 0)],
    "unchecked": [],
    "findings": [("stale.example", "tls.summary", None, "met", 1, None, None)],
}
# Columns of the compliance table and where a record holds each.
_COMPLIANCE_COLUMNS = {
    "compliance_finding_uid": ("finding_info", "uid"),
    "compliance_control": ("compliance", "control"),
    "compliance_status_id": ("compliance", "status_id"),
    "compliance_status_code": ("compliance", "status_code"),
    "compliance_status_detail": ("compliance", "status_detail"),
    "compliance_target_name": ("target", "name"),
    "compliance_check_wanted": ("check", "wanted"),
    "compliance_check_outside": ("check", "outside"),
    "compliance_report_failed": ("report", "failed"),
    "compliance_report_unreadable": ("report", "unreadable"),
}


def _compliance_rows() -> list[dict[str, Any]]:
    """The compliance table's rows, each naming in `message` the example it came from."""
    now = datetime.now(UTC)
    # One minute holds every row in the range, so the failures chart has one bar.
    minute = now.replace(second=0, microsecond=0) - timedelta(minutes=2)
    rows = []
    for second, (name, host, changes) in enumerate(_COMPLIANCE_ROWS):
        record = json.loads(json.dumps(_RECORDS[name]))
        label = [host, name] if host else [name]
        if host:
            record["device"]["hostname"] = host
            # A reporter writes the host's name in lower case here.
            if finding := record.get("finding_info"):
                finding["uid"] = finding["uid"].replace("web1.example", host.lower())
        result = {k: v for k, v in changes.items() if k != "age"}
        record.get("compliance", {}).update(result)
        code = result.get("status_code")
        if code and not host:
            label.append(code)
        if code == "unknown":
            record["report"]["unreadable"] = 1
        age = changes.get("age")
        row = {
            "_timestamp": now - timedelta(seconds=age)
            if age
            else minute + timedelta(seconds=second),
            "_json": {},
            "message": " ".join(label),
            "host_name": record["device"]["hostname"],
            "event_severity": record["severity_id"],
            "compliance_class_uid": record["class_uid"],
            "compliance_product_name": record["metadata"]["product"]["name"],
        }
        for column, (block, key) in _COMPLIANCE_COLUMNS.items():
            if key in record.get(block, {}):
                row[column] = record[block][key]
        rows.append(row)
    return rows


def _insert(ch_client: Any, database: str, table: str, row: dict[str, Any]) -> None:
    ch_client.insert(table, [list(row.values())], column_names=list(row), database=database)


def test_the_xdr_pack_installs_on_an_empty_deployment(
    stack: SimpleNamespace, ch_client: Any
) -> None:
    """The API alone makes each table, topic and route, and a remove keeps the tables."""
    shutil.copytree(SHIPPED / "xdr", stack.packs / "xdr")
    names = ["compliance", "linux", "macos", "windows"]
    crud = stack.app.state.gitcrud
    body = {"orgs": ["acme"]}

    def send(change: str, sent: dict[str, Any]) -> dict[str, Any]:
        reply = stack.client.post(f"/api/v1/packs/xdr/{change}", json=sent, headers=stack.headers)
        assert reply.status_code == 200, reply.text
        return reply.json()

    def head() -> dict[str, str]:
        return remote_blobs(stack.remote, ("",))

    before = head()
    planned = send("plan", body)
    assert head() == before
    assert not _tables(ch_client, stack.database) & set(names)

    installed = send("install", body)

    assert installed["sources_pending"] == names
    assert installed["warnings"] == planned["warnings"]
    order = crud.get("gov_settings", "ingest-order")
    assert {f"source.{name}" for name in names} <= set(order["_source"])

    def applied() -> set[bool | None]:
        pack = stack.client.get("/api/v1/packs/xdr", headers=stack.headers).json()
        return {o["applied"] for o in pack["objects"] if o["kind"] == "sources"}

    _wait(lambda: applied() == {True}, "tables")
    builder = SchemaBuilderV2(schemas_base_dir=dfe_schemas.schemas_root())
    for name in names:
        columns = _names(
            ch_client,
            "SELECT name FROM system.columns WHERE database = {db:String} AND table = {t:String}",
            db=stack.database,
            t=name,
        )
        source = Source.model_validate(crud.get("sources", name))
        wanted = {(c.name,) for c in builder.load_columns_for_source_version(source)}
        assert wanted <= columns, f"{name}: {sorted(wanted - columns)}"
        overlay = f"dfe-transform-elastic-{name}-values"
        _wait(lambda overlay=overlay: overlay in crud.list("helmvars"), overlay)
        assert landing_topic(name) in str(crud.get("helmvars", overlay))
    _settled(stack)

    for name, events in _ENDPOINT_EVENTS.items():
        for event in events:
            at = datetime.now(UTC) - timedelta(seconds=event.get("age", 60))
            columns = {k: v for k, v in event.items() if k != "age"}
            _insert(ch_client, stack.database, name, {"_timestamp": at, "_json": {}, **columns})
    answers = _tile_answers(ch_client, stack.database)
    assert {tile: answers[tile] for tile in _TILE_ANSWERS} == _TILE_ANSWERS

    for row in _compliance_rows():
        _insert(ch_client, stack.database, "compliance", row)
    for host in _REPORTING_HOSTS:
        at = datetime.now(UTC) - timedelta(seconds=60)
        event = {"_timestamp": at, "_json": {}, "host_name": host}
        _insert(ch_client, stack.database, "linux", event)
    for rule, matched in _RULE_MATCHES.items():
        where = yaml_load(SHIPPED / "xdr" / "rules" / f"{rule}.yaml")["where_clause"]
        sql = f"SELECT message FROM `{stack.database}`.compliance WHERE {where} ORDER BY 1"
        assert [row[0] for row in ch_client.query(sql).result_rows] == matched, rule
    answers = _tile_answers(ch_client, stack.database)
    shown = {tile: answers["compliance", tile] for tile in _COMPLIANCE_ANSWERS}
    assert shown == _COMPLIANCE_ANSWERS
    past = _tile_answers(ch_client, stack.database, hours=3, ended=28)
    assert {tile: past["compliance", tile] for tile in _PAST_ANSWERS} == _PAST_ANSWERS
    # A scan 30 hours old is no pass, however far back the range starts.
    wide = _tile_answers(ch_client, stack.database, hours=72)["compliance", "host-state"]
    assert [row for row in wide if row[0] == "stale.example"] == [
        ("stale.example", "No report", 0, 0)
    ]

    settled = head()
    send("update", {})
    _settled(stack)
    assert head() == settled

    send("remove", {})
    _settled(stack)
    assert not [name for name in names if name in crud.list("sources")]
    assert set(names) <= _tables(ch_client, stack.database)
