#  Project:      dfe-engine
#  File:         tests/integration/test_governance/test_hunt_runner_identity.py
#  Purpose:      The hunt runner's own ClickHouse user runs a hunt and reaches nothing else
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""``dfe_hunt_runner`` runs a real hunt as itself, and is refused everything else.

The worker runs ``INSERT ... SELECT`` built from rule text, so the identity it runs
as decides what a crafted rule can reach. The service-only reconcile mints the user
on the password a deployment provides, exactly as startup does with tenant isolation
off. The runner then ticks over a rule compiled from real files, connected as that
user, and the table functions and DDL a crafted rule would reach for are refused.

A rule's statement also runs under the org row policies. Those tests take the engine's
own org condition out of every statement, so what still holds is ClickHouse's.

The catalogue flag comes from the dfe-schemas wheel, so it is set here the way the
role catalogue's 1.1.0 sets it, and so is the grant its 1.5.0 adds. No mocks: a real ClickHouse and a real file store.
"""

import json
import time
import uuid
from collections.abc import Collection
from types import SimpleNamespace

import clickhouse_connect
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from common.hunt_files import write_hunt, write_rule

from dfe_engine.api.v1 import rulesV2
from dfe_engine.clickhouse.all_sources import ALL_SOURCES, merge_columns, merge_table_ddl
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.feeds.runner_trials import RunnerTrials
from dfe_engine.feeds.types import SourceView
from dfe_engine.governance.ch.models import default_service_roles, default_tiers, tenant_policy_name
from dfe_engine.governance.ch.reconciler import ChRbacReconciler, fence_tables
from dfe_engine.hunts import hunt_output, rule_compiler, rule_guard, rule_json_paths
from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.execution_cost import measure_hunt_cost
from dfe_engine.hunts.org_fence import rule_settings
from dfe_engine.hunts.rule_batches import group_rules, window_parameters
from dfe_engine.hunts.rule_creation_service import RuleCreateRequest, RuleCreationService
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.safe_horizon import read_safe_horizon
from dfe_engine.hunts.schedule import current_fire
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.worker import EmptyHuntQuery, HuntWorker
from dfe_engine.schema.applier import live_columns
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import (
    ClickHouseSettings,
    DetectionGuardSettings,
    DFESettings,
    FeedsSettings,
    SecretsSettings,
)
from dfe_engine.sigma.plain_sql import Column
from tests.support.batch_rules import batch_rule

from .conftest import drop_safely

pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]

_RUNNER_USER = "dfe_hunt_runner"
_PROVIDED = "Provided4By7The2Deploy9Layer"  # gitleaks:allow - throwaway test password
# Unroutable by design: a request that leaves ClickHouse fails to connect, which is
# a different error from the grant refusal these assertions look for.
_URL = "url('http://127.0.0.1:9/leak.csv', 'CSV', 'c String')"
_READ_REMOTE = "READ ON REMOTE"
_S3 = "s3('http://127.0.0.1:9/bucket/key.csv', 'CSV', 'c String')"


def _service_users() -> list[str]:
    return [r.user() for r in default_service_roles() if r.mint_user or r.name == "hunt_runner"]


@pytest.fixture
def runner_world(request, ch_client, ch_params, dfe_db, tmp_path):
    """The service users reconciled into ``dfe_db``, and a client connected as the runner.

    The parameter ``isolated`` runs the full reconcile a deployment with tenant isolation on
    does. Without it the service roles alone are reconciled, as with isolation off.
    """
    taken = {
        r[0]
        for r in ch_client.query("SELECT name FROM system.users").result_rows
        if r[0] in _service_users()
    }
    if taken:
        pytest.skip(f"refusing to reconcile: service users already exist here: {sorted(taken)}")

    roles = [
        r.model_copy(update={"mint_user": True, "grants": [*{*r.grants, _READ_REMOTE}]})
        if r.name == "hunt_runner"
        else r
        for r in default_service_roles()
    ]
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
    reconciler = ChRbacReconciler(
        ch_client,
        secrets_store=store,
        database=dfe_db,
        provided_passwords={"hunt_runner": _PROVIDED},
    )

    def reconcile():
        if getattr(request, "param", "") == "isolated":
            return reconciler.reconcile(
                tiers=default_tiers(), service_roles=roles, orgs=[], bindings=[]
            )
        return reconciler.reconcile_service_roles(roles)

    runner = None
    try:
        result = reconcile()
        runner = clickhouse_connect.get_client(
            host=ch_params["host"],
            port=ch_params["port"],
            username=_RUNNER_USER,
            password=_PROVIDED,
            secure=ch_params["secure"],
        )
        yield SimpleNamespace(
            result=result,
            store=store,
            runner=runner,
            db=dfe_db,
            reconcile=reconcile,
            reconciler=reconciler,
        )
    finally:
        if runner is not None:
            runner.close()
        for role in roles:
            drop_safely(ch_client, f"DROP USER IF EXISTS `{role.user()}`")
            drop_safely(ch_client, f"DROP ROLE IF EXISTS `{role.role()}`")
            drop_safely(ch_client, f"DROP SETTINGS PROFILE IF EXISTS `{role.profile()}`")


def _refusal(client, sql: str) -> str:
    """The error ClickHouse answers ``sql`` with. Fails the test if it runs."""
    with pytest.raises(DatabaseError) as caught:
        client.query(sql)
    return str(caught.value)


def test_the_runner_user_carries_the_provided_password(runner_world):
    assert runner_world.result.errors == []
    assert "service/hunt_runner" in runner_world.result.minted
    assert runner_world.store.get("ch/service/hunt_runner") == _PROVIDED
    who = runner_world.runner.query("SELECT currentUser()").result_rows[0][0]
    assert who == _RUNNER_USER


def test_a_hunt_runs_as_the_runner_user(runner_world, ch_client, tmp_path):
    db = runner_world.db
    runner_client = runner_world.runner
    hunt = f"ident_{uuid.uuid4().hex[:8]}"
    rule_id = f"{hunt}_rule"
    org = f"org-{uuid.uuid4().hex[:8]}"
    write_rule(tmp_path / "rules", rule_id, "isNotNull(_timestamp)")
    write_hunt(tmp_path / "hunts", hunt, rule_id, db, customers=[org])
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")

    fire = current_fire(hunt, 60, int(time.time()))
    now = fire + 1
    ch_client.command(
        f"INSERT INTO `{db}`.`main` (_timestamp_load, _timestamp, _org_id) "
        f"SELECT toDateTime64({fire} - 1 - number, 3), toDateTime64({fire} - 1 - number, 3), "
        f"'{org}' FROM numbers(3)"
    )
    coord = ChCoordinator(
        runner_client, database=db, worker_id="ident", sleep=lambda _s: None, monotonic=lambda: 0.0
    )
    coord.ensure_schema()
    coord.heartbeat(now, 15.0)

    assert HuntRunner(coord, HuntWorker(runner_client, coord), specs, cap=2).tick(now) == 1
    detections = runner_client.query(
        f"SELECT count() FROM `{db}`.detection WHERE hunt_name = {{h:String}}",
        parameters={"h": hunt},
    ).result_rows[0][0]
    assert detections == 3


OWN, OTHER = "own-org", "other-org"
# A rule, and how many of the three rows each org holds it matches within its own org.
_RULES = {
    "every-row": ("isNotNull(_raw)", 3),
    "another-orgs-record": ("_raw = 'held-back'", 0),
    "fails-on-the-other-orgs-record": ("toUInt32(ifNull(_raw, '0')) = 1", 3),
}


@pytest.fixture
def no_org_condition(monkeypatch):
    """The engine's own org condition gone from every statement that runs a rule."""
    for module in (hunt_output, rule_guard, rule_json_paths):
        monkeypatch.setattr(module, "tenant_condition", lambda _ids, _row="": "1")


def _land_both_orgs(ch_client, db: str, table: str, before: int) -> None:
    """Three rows an org, loaded in the seconds before *before*, in one wide part."""
    ch_client.command(
        f"ALTER TABLE `{db}`.`{table}` MODIFY SETTING"
        " min_bytes_for_wide_part = 0, min_rows_for_wide_part = 0"
    )
    ch_client.command(
        f"INSERT INTO `{db}`.`{table}` (_timestamp_load, _timestamp, _org_id, _raw)"
        f" SELECT toDateTime64({before} - 1 - intDiv(number, 2), 3) AS at, at,"
        f" if(number % 2 = 0, '{OWN}', '{OTHER}'), if(number % 2 = 0, '1', 'held-back')"
        " FROM numbers(6)"
    )


def _orgs(client, sql: str) -> list[str]:
    return sorted(row[0] for row in client.query(sql).result_rows)


@pytest.mark.parametrize("name", _RULES)
@pytest.mark.parametrize("runner_world", ["isolated", "service-roles"], indirect=True)
def test_clickhouse_alone_holds_a_hunt_to_its_orgs(
    runner_world, ch_client, tmp_path, no_org_condition, name
):
    """The insert and the cap's count read one org, and the runner's own reads stay whole."""
    where, matched = _RULES[name]
    db, client, cap = runner_world.db, runner_world.runner, 2
    hunt = f"held_{uuid.uuid4().hex[:8]}"
    write_rule(tmp_path / "rules", f"{hunt}_rule", where)
    write_hunt(tmp_path / "hunts", hunt, f"{hunt}_rule", db, customers=[OWN])
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules", max_detections=cap)
    fire = current_fire(hunt, 60, int(time.time()))
    _land_both_orgs(ch_client, db, "main", fire)
    coord = ChCoordinator(client, database=db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()

    assert HuntRunner(coord, HuntWorker(client, coord), specs, cap=2).tick(fire + 1) == 1

    found = ch_client.query(
        f"SELECT _org_id, toJSONString(_json) FROM `{db}`.detection WHERE hunt_name = '{hunt}'"
    ).result_rows
    summaries = [json.loads(record) for _org, record in found if "dfe_capped" in record]
    detected = [org for org, record in found if "dfe_capped" not in record]
    assert detected == [OWN] * min(matched, cap)
    assert [summary["matched"] for summary in summaries] == ([matched] if matched else [])
    assert coord.get_watermark(hunt) == fire
    assert _orgs(client, f"SELECT _org_id FROM `{db}`.main") == [OTHER] * 3 + [OWN] * 3


@pytest.mark.parametrize("name", _RULES)
def test_clickhouse_alone_holds_a_preview_and_a_run_to_the_callers_orgs(
    runner_world, ch_client, ch_params, tmp_path, no_org_condition, monkeypatch, name
):
    """The API asks as the runner's user, so its answer has the same second layer."""
    where, matched = _RULES[name]
    db = runner_world.db
    _land_both_orgs(ch_client, db, "main", int(time.time()))
    settings = DFESettings(
        env="test",
        clickhouse=ClickHouseSettings(**ch_params, data_database=db),
        secrets=SecretsSettings(provider="file", path=str(tmp_path / "secrets")),
    )
    monkeypatch.setattr(rulesV2, "_source_read", lambda *_args: (db, "main", ""))
    engine = ClickHouseManager({f"ch_{key}": value for key, value in ch_params.items()})
    monkeypatch.setattr(ClickHouseManager, "_instance", engine)

    try:
        ran = rulesV2._run_stored_rule(
            name="r1",
            source_name="main",
            cost_window_minutes=60,
            tenant_ids=[OWN],
            settings=settings,
            registry=None,
            sources=None,
            schemas=None,
            rule=Rule(rule_id="r1", name="r1", where_clause=where),
        )
    finally:
        engine.close()

    assert ran.sql_errors == []
    assert [row["_org_id"] for row in ran.results] == [OWN] * matched
    estimate = ran.cost_estimate
    assert (estimate.estimated_rows, estimate.rows_in_window) == (matched, 3)


@pytest.fixture
def rule_checks(runner_world, ch_params, monkeypatch):
    """The service a rule save checks through: the engine's client, and the runner's for a held author."""
    engine = ClickHouseManager({f"ch_{key}": value for key, value in ch_params.items()})
    monkeypatch.setattr(ClickHouseManager, "_instance", engine)
    yield RuleCreationService(
        ch_config={"ch_host": ch_params["host"]},
        rule_client=lambda: runner_world.runner,
        data_database=runner_world.db,
    )
    engine.close()


def _preview(service: RuleCreationService, db: str, table: str, where: str):
    rule = Rule(rule_id="r1", name="r1", source_db=db, source_table=table, where_clause=where)
    return service._preview_volume(rule, 60, [OWN])


def test_a_held_preview_gives_one_answer_for_a_closed_table(runner_world, ch_client, rule_checks):
    """The answer names what the author typed, and no other table."""
    db = runner_world.db
    ch_client.command(f"CREATE TABLE `{db}`.closed_table AS `{db}`.main")
    ch_client.command(f"CREATE TABLE `{db}`.dropped_table AS `{db}`.main")
    fence_tables(ch_client, database=db, tables=["dropped_table"])
    ch_client.command(f"DROP TABLE `{db}`.dropped_table SYNC")
    asked = ("closed_table", "closed_tabl", "mian", "nothing_like_it", "dropped_table")

    answers = {
        table: _preview(rule_checks, db, table, where).warnings[0].replace(table, "<typed>")
        for table in asked
        for where in ("_raw = 'a'", "hiden = 1")
    }

    assert len(set(answers.values())) == 1, answers
    [answer] = set(answers.values())
    assert f"{db}.<typed> is not a table your orgs can read" in answer
    assert db not in answer.replace(f"{db}.<typed>", "")


def test_a_held_preview_of_all_sources_counts_the_callers_orgs(
    runner_world, ch_client, rule_checks
):
    db = runner_world.db
    ch_client.command(f"CREATE TABLE `{db}`.second AS `{db}`.main")
    for table in ("main", "second"):
        _land_both_orgs(ch_client, db, table, int(time.time()))
    columns = merge_columns(
        landing_columns=live_columns(client=ch_client, database=db, table="main"),
        landing_table="main",
    )
    ch_client.command(merge_table_ddl(columns=columns, database=db, members=["main", "second"]))
    fence_tables(ch_client, database=db)

    found = _preview(rule_checks, db, ALL_SOURCES, "_raw = '1'")
    other = _preview(rule_checks, db, ALL_SOURCES, "_raw = 'held-back'")

    assert (found.estimated_rows, found.rows_in_window) == (6, 6), found.warnings
    assert (other.estimated_rows, other.rows_in_window) == (0, 6), other.warnings


def test_a_hunt_writes_to_a_results_table_its_save_fenced(
    runner_world, ch_client, rule_checks, tmp_path
):
    """The insert reads past detections out of the results table, so the rule role must reach it."""
    db, client = runner_world.db, runner_world.runner
    ch_client.command(f"CREATE TABLE `{db}`.my_results AS `{db}`.detection")
    hunt = f"own_{uuid.uuid4().hex[:8]}"
    write_rule(tmp_path / "rules", f"{hunt}_rule", "isNotNull(_raw)")
    write_hunt(tmp_path / "hunts", hunt, f"{hunt}_rule", db, customers=[OWN])
    path = tmp_path / "hunts" / f"{hunt}.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(f"{db}.detection", f"{db}.my_results"),
        encoding="utf-8",
    )
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules", max_detections=100)
    fire = current_fire(hunt, 60, int(time.time()))
    _land_both_orgs(ch_client, db, "main", fire)
    coord = ChCoordinator(client, database=db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()

    with pytest.raises(DatabaseError, match="ACCESS_DENIED"):
        HuntWorker(client, coord).run(specs[hunt], fire)

    rule_checks.fence_targets([(db, "detection"), (db, "my_results")])

    assert HuntRunner(coord, HuntWorker(client, coord), specs, cap=2).tick(fire + 1) == 1
    assert _orgs(ch_client, f"SELECT _org_id FROM `{db}`.my_results") == [OWN] * 3


def test_a_results_table_has_its_policy_before_it_is_made(runner_world, ch_client, rule_checks):
    db = runner_world.db

    assert rule_checks.fence_targets([(db, "later_results")])
    ch_client.command(f"CREATE TABLE `{db}`.later_results AS `{db}`.detection")

    held = ch_client.query(
        "SELECT short_name FROM system.row_policies"
        f" WHERE database = '{db}' AND table = 'later_results'"
    ).result_rows
    assert held == [(tenant_policy_name(db, "later_results"),)]


def _plan(service: RuleCreationService, table: str, where: str, tenant_ids) -> list[str]:
    sql = f"SELECT * FROM {table} WHERE {where}"
    return [error.message for error in service.validate_sql(sql, tenant_ids=tenant_ids)]


def test_a_held_authors_rule_is_planned_as_the_hunt_runs_it(runner_world, ch_client, rule_checks):
    """A refusal quotes the table's columns, so a table with no fence is not planned at all."""
    db = runner_world.db
    ch_client.command(
        f"CREATE TABLE `{db}`.unfenced (_org_id String, hidden UInt8)"
        " ENGINE = MergeTree ORDER BY tuple()"
    )
    fenced, unfenced = f"`{db}`.main", f"`{db}`.unfenced"

    assert _plan(rule_checks, fenced, "_raw = 'a'", [OWN]) == []
    [refused] = _plan(rule_checks, fenced, "nope = 1", [OWN])
    assert "`nope` is not a column" in refused
    for where in ("hidden = 1", "hiden = 1", "hidden = [1]"):
        assert _plan(rule_checks, unfenced, where, [OWN]) == [], where
        assert _preview(rule_checks, db, "unfenced", where).estimated_rows is None
    [seen] = _plan(rule_checks, unfenced, "hiden = 1", None)
    assert "`hiden` is not a column" in seen


def test_clickhouse_alone_holds_the_json_path_check_to_the_authors_orgs(
    runner_world, ch_client, rule_checks, no_org_condition
):
    db = runner_world.db
    for org, field in ((OWN, "ours"), (OTHER, "theirs")):
        ch_client.command(
            f"INSERT INTO `{db}`.main (_timestamp_load, _timestamp, _org_id, _json)"
            f" SELECT now(), now(), '{org}', '{{\"{field}\": 1}}'"
        )
    request = RuleCreateRequest(
        name="Rule", user_sql=f"SELECT * FROM `{db}`.main WHERE _json.theirs = 1"
    )

    [warning] = rule_checks.create_rule(request, "rule", tenant_ids=[OWN]).json_path_warnings

    assert warning.startswith("_json.theirs did not appear")
    assert rule_checks.create_rule(request, "rule").json_path_warnings == []


def test_a_rule_reads_a_new_table_only_once_it_is_fenced(runner_world, ch_client):
    db, client = runner_world.db, runner_world.runner
    ch_client.command(f"CREATE TABLE `{db}`.fresh AS `{db}`.main")
    _land_both_orgs(ch_client, db, "fresh", int(time.time()))
    read = f"SELECT _org_id FROM `{db}`.fresh"
    held = rule_settings([OWN])

    with pytest.raises(DatabaseError, match="ACCESS_DENIED"):
        client.query(read, settings=held)
    fence_tables(ch_client, database=db, tables=["fresh"])

    assert client.query(read, settings=held).result_rows == [(OWN,)] * 3
    with pytest.raises(DatabaseError, match="SQL_current_tenant_id"):
        client.query(read, settings={"role": held["role"]})
    assert _orgs(client, read) == [OTHER] * 3 + [OWN] * 3


@pytest.mark.parametrize("runner_world", ["isolated"], indirect=True)
@pytest.mark.parametrize("after", ["discover_tables", "discover_org_id_tables"])
def test_a_source_deployed_during_a_reconcile_is_fenced_and_readable(
    runner_world, ch_client, monkeypatch, after
):
    """The source lands, fenced, once the reconcile has made one of its two lists of tables."""
    db, client, reconciler = runner_world.db, runner_world.runner, runner_world.reconciler
    listed = getattr(reconciler, after)

    def deploy(*dbs: list[str]) -> Collection[tuple[str, str]]:
        monkeypatch.setattr(reconciler, after, listed)
        found = listed(*dbs)
        ch_client.command(f"CREATE TABLE `{db}`.late AS `{db}`.main")
        fence_tables(ch_client, database=db, tables=["late"])
        return found

    monkeypatch.setattr(reconciler, after, deploy)
    assert runner_world.reconcile().errors == []
    policies = (
        "SELECT count() FROM system.row_policies WHERE database = {db:String} AND table = 'late'"
    )
    assert ch_client.query(policies, parameters={"db": db}).result_rows == [(1,)]
    _land_both_orgs(ch_client, db, "late", int(time.time()))

    read = f"SELECT _org_id FROM `{db}`.late"
    assert client.query(read, settings=rule_settings([OWN])).result_rows == [(OWN,)] * 3


@pytest.mark.parametrize("runner_world", ["isolated"], indirect=True)
def test_a_rule_loses_a_view_with_its_policy_when_the_runner_has_no_password(
    runner_world, ch_client
):
    db, client = runner_world.db, runner_world.runner
    ch_client.command(f"CREATE VIEW `{db}`.seen AS SELECT _org_id FROM `{db}`.main")
    assert runner_world.reconcile().errors == []
    read, held = f"SELECT count() FROM `{db}`.seen", rule_settings([OWN])
    assert client.query(read, settings=held).result_rows == [(0,)]

    ch_client.command(f"CREATE OR REPLACE VIEW `{db}`.seen AS SELECT _uuid FROM `{db}`.main")
    ChRbacReconciler(ch_client, database=db).reconcile(
        tiers=default_tiers(), service_roles=default_service_roles(), orgs=[], bindings=[]
    )

    with pytest.raises(DatabaseError, match="ACCESS_DENIED"):
        client.query(read, settings=held)


@pytest.mark.parametrize("runner_world", ["isolated"], indirect=True)
def test_a_second_reconcile_changes_nothing_a_hunt_reads(runner_world, ch_client):
    db, client = runner_world.db, runner_world.runner
    _land_both_orgs(ch_client, db, "main", int(time.time()))
    grants = "SHOW GRANTS FOR dfe_hunt_rule_role"
    before = ch_client.query(grants).result_rows

    assert runner_world.reconcile().errors == []

    assert ch_client.query(grants).result_rows == before
    read = f"SELECT _org_id FROM `{db}`.main"
    held = client.query(read, settings=rule_settings([OWN])).result_rows
    assert held == [(OWN,)] * 3
    assert len(_orgs(client, read)) == 6


@pytest.mark.parametrize(
    "read",
    [
        pytest.param("clusterAllReplicas('{{cluster}}', `{db}`.main)", id="clusterAllReplicas"),
        pytest.param("cluster('{{cluster}}', `{db}`.main)", id="cluster"),
        pytest.param("remote('127.0.0.1:9000', `{db}`.main)", id="remote"),
    ],
)
def test_a_rule_reads_no_other_server_whatever_the_runner_may(
    runner_world, ch_client, tmp_path, rule_checks, monkeypatch, read
):
    """The engine refuses the text, and with that taken out ClickHouse refuses the read."""
    db, client = runner_world.db, runner_world.runner
    source = read.format(db=db)
    where = f"1 IN (SELECT toUInt8(count() >= 0) FROM {source})"
    hunt = f"away_{uuid.uuid4().hex[:8]}"
    fire = current_fire(hunt, 60, int(time.time()))
    _land_both_orgs(ch_client, db, "main", fire)
    write_rule(tmp_path / "rules", f"{hunt}_rule", where)
    write_hunt(tmp_path / "hunts", hunt, f"{hunt}_rule", db, customers=[OWN])
    coord = ChCoordinator(client, database=db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()

    def spec():
        return load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")[hunt]

    # The runner holds the grant, so what refuses the rule isn't its absence.
    assert _READ_REMOTE.split()[-1] in str(
        client.query("SHOW GRANTS FOR dfe_hunt_runner_role").result_rows
    )
    with pytest.raises(EmptyHuntQuery, match="refused rule"):
        HuntWorker(client, coord).run(spec(), fire)

    monkeypatch.setattr(rule_compiler, "refuse_rule_condition", lambda *_args, **_kwargs: None)
    with pytest.raises(DatabaseError, match="ACCESS_DENIED"):
        HuntWorker(client, coord).run(spec(), fire)
    estimate = json.loads(measure_hunt_cost(client, spec(), DetectionGuardSettings())[1])
    assert estimate["estimated_rows"] is None
    assert "Not enough privileges" in str(estimate["warnings"])
    assert _preview(rule_checks, db, "main", where).estimated_rows is None
    assert _preview(rule_checks, db, "main", "isNotNull(_raw)").estimated_rows == 3

    column = Column(f"(SELECT toString(count()) FROM {source})")
    for cap in (1000, None):
        [group] = group_rules(
            [batch_rule("r", db, column=column, orgs=(OWN,))],
            hunt_id=hunt,
            cap=cap,
            timestamp_field="_timestamp_load",
        )
        [part] = group.parts(group.rules)[0]
        with pytest.raises(DatabaseError, match="ACCESS_DENIED"):
            client.query(
                part.sql,
                parameters=window_parameters(fire - 60, fire),
                settings=rule_settings([OWN]),
            )


def test_the_runner_reads_the_horizon_of_every_replica(runner_world, monkeypatch):
    """The one read its grant is for, which falls back to the answering replica when refused."""
    asked = []
    query = runner_world.runner.query

    def record(sql, *args, **kwargs):
        answer = query(sql, *args, **kwargs)
        asked.append(sql)
        return answer

    monkeypatch.setattr(runner_world.runner, "query", record)
    read_safe_horizon(runner_world.runner, [(runner_world.db, "main")], commit_allowance_seconds=10)
    assert ["clusterAllReplicas" in sql for sql in asked] == [True]


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT * FROM {_URL}",
        f"SELECT * FROM {_S3}",
        "SELECT * FROM remote('127.0.0.1:9', system.one)",
        "SELECT * FROM file('leak.csv', 'CSV', 'c String')",
        "SELECT name FROM system.users",
    ],
    ids=["url", "s3", "remote", "file", "system-users"],
)
def test_a_crafted_read_is_refused_by_grant(runner_world, sql):
    message = _refusal(runner_world.runner, sql)
    assert "ACCESS_DENIED" in message, message


def test_an_insert_select_from_url_is_refused_by_grant(runner_world):
    db = runner_world.db
    with pytest.raises(DatabaseError, match="ACCESS_DENIED"):
        runner_world.runner.command(
            f"INSERT INTO `{db}`.detection (hunt_name) SELECT c FROM {_URL}"
        )


def test_ddl_is_refused_by_grant(runner_world):
    db = runner_world.db
    with pytest.raises(DatabaseError, match="ACCESS_DENIED"):
        runner_world.runner.command(f"CREATE TABLE `{db}`.made (x UInt8) ENGINE = Memory")


def test_the_admin_reaches_url_so_the_refusal_is_the_grant(runner_world, ch_client):
    """The control: the same url() as the admin gets past the grant and fails on the network."""
    # max_execution_time doesn't stop url()'s retries of the refused port, which run for minutes.
    message = _refusal(ch_client, f"SELECT * FROM {_URL} SETTINGS http_max_tries = 1")
    assert "Connection refused" in message, message


@pytest.mark.parametrize(
    ("table", "ready"),
    [
        pytest.param("main", True, id="fenced"),
        pytest.param("unfenced", False, id="no_tenant_policy"),
        pytest.param("gone", False, id="no_table"),
    ],
)
def test_a_feed_trial_reads_only_a_table_the_rule_role_may(runner_world, ch_client, table, ready):
    db = runner_world.db
    ch_client.command(f"CREATE TABLE `{db}`.unfenced AS `{db}`.main")
    for name in ("main", "unfenced"):
        ch_client.command(
            f"INSERT INTO `{db}`.`{name}` (_timestamp_load, _timestamp, _org_id) "
            f"SELECT now() - INTERVAL 2 DAY, now() - INTERVAL 2 DAY, '{OWN}'"
        )
    view = SourceView("main", db, table, frozenset(), {}, {})
    trials = RunnerTrials(lambda: runner_world.runner, FeedsSettings)

    assert trials.ready(view, [OWN]) == ({OWN} if ready else set())
