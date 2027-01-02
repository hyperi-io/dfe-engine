#  Project:      dfe-engine
#  File:         tests/integration/test_hunt_schedule_scaler.py
#  Purpose:      Live-CH proof the deterministic-due scaler query counts reality
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The KEDA scaler query against real ClickHouse (no mocks).

Proves ``due_query`` (run via ``due_count``) implements the parity predicate the
unit test pins: it counts exactly the hunts a worker would run - due, not already
completed at this fire, and unclaimed - and it EXCLUDES tombstoned (deleted) hunts,
those with a future watermark (fire already done), and those holding an active
lease. Determinism against the server's real now() is achieved with interval=2,
offset=0 hunts (fire = now//2*2 <= now, so always due) and forced not-due cases.
The schedule and coordination tables are the ones the schema phase applies, from
the ``dfe_db`` fixture.
"""

import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

import clickhouse_connect
import pytest
from common.hunt_files import write_hunt, write_rule

from dfe_engine.hunts import runner_cli
from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.run_alert import AlertStatus, RunAlert
from dfe_engine.hunts.run_status import clear_auto_disable
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.schedule import (
    due_count,
    phase_offset,
    publish_schedule,
    read_schedule,
    write_offsets,
)
from dfe_engine.hunts.schedule_mode import ScheduleMode
from dfe_engine.hunts.schedule_publish import StoredHuntSchedule
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.settings import (
    ClickHouseSettings,
    DFESettings,
    HuntsSettings,
)


def _spec(hunt_id: str, interval: int = 2) -> HuntSpec:
    # interval=2 -> phase offset 0, so the current fire (now//2*2) is always <= now
    return HuntSpec(hunt_id=hunt_id, interval_seconds=interval)


def test_due_count_counts_exactly_the_runnable_hunts(ch_client, dfe_db):
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()  # hunt_lease / hunt_watermark / hunt_state (the LEFT JOINs)

    server_now = int(ch_client.query("SELECT toInt64(now())").result_rows[0][0])

    specs = {h: _spec(h) for h in ("due1", "due2", "notdue_wm", "notdue_lease", "gone")}
    assert publish_schedule(ch_client, dfe_db, specs) == 5

    # notdue_wm: watermark far in the future -> this fire already "done" -> NOT due
    coord.set_watermark("notdue_wm", server_now + 10**9)
    # notdue_lease: an active lease (lease_until = now + 300) -> running -> NOT due
    assert coord.try_claim("notdue_lease", fire=server_now, now=server_now) is True
    # 'gone' is removed from config and re-published -> tombstoned (enabled=0)
    del specs["gone"]
    publish_schedule(ch_client, dfe_db, specs)

    # Only due1 + due2 are due-and-unclaimed. gone is tombstoned, notdue_wm/lease excluded.
    assert due_count(ch_client, dfe_db) == 2


def test_due_count_is_zero_when_all_caught_up(ch_client, dfe_db):
    """Scale-to-zero: when every hunt's fire is completed, the backlog is 0."""
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    server_now = int(ch_client.query("SELECT toInt64(now())").result_rows[0][0])

    specs = {h: _spec(h) for h in ("h1", "h2", "h3")}
    publish_schedule(ch_client, dfe_db, specs)
    # advance every watermark past any plausible current fire -> nothing owed
    for h in specs:
        coord.set_watermark(h, server_now + 10**9)

    assert due_count(ch_client, dfe_db) == 0


def test_due_count_wakes_for_a_run_now_and_not_for_a_stopped_hunt(ch_client, dfe_db):
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    server_now = int(ch_client.query("SELECT toInt64(now())").result_rows[0][0])
    specs = {h: _spec(h, interval=86400) for h in ("asked", "stopped")}
    half_a_day_off = (server_now + 43200) % 86400
    publish_schedule(ch_client, dfe_db, specs, offsets=dict.fromkeys(specs, half_a_day_off))
    # Both are past their scheduled fire and short of the next one.
    for h in specs:
        coord.set_watermark(h, server_now - 10)
    assert due_count(ch_client, dfe_db) == 0

    coord.request_run("asked", server_now - 5)
    coord.request_run("stopped", server_now - 5)
    assert due_count(ch_client, dfe_db) == 2

    coord.record_auto_disable("stopped", "memory limit", server_now)
    assert due_count(ch_client, dfe_db) == 1

    clear_auto_disable(ch_client, dfe_db, "stopped")
    assert due_count(ch_client, dfe_db) == 2


def test_a_hunt_removed_then_added_back_is_scheduled_again(ch_client, dfe_db):
    """The re-add writes the same block as the first publish, and it has to land.

    A Replicated table drops an insert identical to a recent one, and ``updated`` is
    filled in by the server, so without the insert settings the tombstone wins. A hunt
    disabled and enabled again leaves and rejoins the specs, so it is this sequence.
    """
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    specs = {h: _spec(h) for h in ("kept", "back")}
    publish_schedule(ch_client, dfe_db, specs)
    publish_schedule(ch_client, dfe_db, {"kept": specs["kept"]})
    assert due_count(ch_client, dfe_db) == 1

    publish_schedule(ch_client, dfe_db, specs)

    enabled = ch_client.query(
        f"SELECT argMax(enabled, updated) FROM `{dfe_db}`.hunt_schedule WHERE hunt_id = 'back'"
    ).result_rows[0][0]
    assert enabled == 1, "the re-added hunt stayed tombstoned"
    assert due_count(ch_client, dfe_db) == 2


@pytest.mark.parametrize("skew", [0, 7200, -7200], ids=["in_step", "fast", "slow"])
def test_due_count_counts_an_owed_alert_only_once_it_is_due(ch_client, dfe_db, skew):
    """A runner scaled to zero sends nothing, so a due alert alone has to wake one.

    A runner whose clock is wrong finds the same alerts due as KEDA's query counts.
    """
    coord = ChCoordinator(
        ch_client,
        database=dfe_db,
        clock=lambda: time.time() + skew,
        sleep=lambda _s: None,
        monotonic=lambda: 0.0,
    )
    coord.ensure_schema()
    server_now = int(ch_client.query("SELECT toInt64(now())").result_rows[0][0])
    later = RunAlert("t", "b", ("ops",), since=server_now, next_try=server_now + 3600)
    # Unmerged, the rows that still say waiting stay beside the one that says sent.
    ch_client.command(f"SYSTEM STOP MERGES `{dfe_db}`.hunt_run")
    coord.record_run("h", server_now, 1, alert=later)
    assert due_count(ch_client, dfe_db) == 0
    assert (coord.owed_alerts(), coord.due_alert("h", server_now)) == ([], None)

    assert coord.record_alert("h", server_now, replace(later, next_try=server_now - 1))
    assert due_count(ch_client, dfe_db) == 1
    assert [(a.hunt_id, a.fire) for a in coord.owed_alerts()] == [("h", server_now)]
    due = coord.due_alert("h", server_now)
    assert due is not None
    assert abs(due[1] - server_now) < 600

    assert coord.record_alert("h", server_now, replace(later, status=AlertStatus.SENT, owed=()))
    older = f"SELECT count() FROM `{dfe_db}`.hunt_run WHERE alert_status = 'waiting'"
    assert ch_client.query(older).result_rows[0][0] == 2
    assert due_count(ch_client, dfe_db) == 0
    assert coord.owed_alerts() == []
    assert coord.waiting_alert("h", server_now)[0] is None


def test_an_alert_for_a_fire_with_no_run_row_is_not_recorded(ch_client, dfe_db):
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)

    assert coord.record_alert("h", 1, RunAlert("t", "b", ("ops",), since=1, next_try=1)) is False


def _hunt(hunt_dir: Path, name: str, *, interval: str = "2s", enabled: bool = True) -> None:
    (hunt_dir / f"{name}.yaml").write_text(
        f'schedule:\n  interval: {interval}\nquery: "SELECT 1 WHERE {{window}}"\n'
        f"enabled: {str(enabled).lower()}\n"
    )


def _schedule_rows(ch_client, dfe_db) -> int:
    return int(ch_client.query(f"SELECT count() FROM `{dfe_db}`.hunt_schedule").result_rows[0][0])


def test_a_running_runner_keeps_the_schedule_current_for_keda(ch_client, dfe_db, tmp_path: Path):
    """The runner's own publish is the only writer on Kubernetes, so each reload must leave KEDA right."""
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    settings = DFESettings(env="test")
    hunt_dir = tmp_path / "hunts"
    hunt_dir.mkdir()

    publisher = runner_cli._SchedulePublisher(ch_client, dfe_db, settings, ScheduleMode.SIMPLE)

    def reload() -> None:
        publisher.publish(load_specs(hunt_dir))

    # A runner starts on an empty table: KEDA can see both hunts with no worker running.
    _hunt(hunt_dir, "a")
    _hunt(hunt_dir, "b")
    reload()
    assert set(read_schedule(ch_client, dfe_db)) == {"a", "b"}
    assert due_count(ch_client, dfe_db) == 2

    # A hunt added in git is scheduled at the next reload.
    _hunt(hunt_dir, "c")
    reload()
    assert set(read_schedule(ch_client, dfe_db)) == {"a", "b", "c"}
    assert due_count(ch_client, dfe_db) == 3

    # One deleted and one disabled stop counting.
    (hunt_dir / "a.yaml").unlink()
    _hunt(hunt_dir, "b", enabled=False)
    reload()
    assert set(read_schedule(ch_client, dfe_db)) == {"c"}
    assert due_count(ch_client, dfe_db) == 1

    # A changed interval is rewritten, and a reload with nothing changed writes nothing.
    _hunt(hunt_dir, "c", interval="4s")
    reload()
    assert read_schedule(ch_client, dfe_db)["c"][0] == 4
    rows = _schedule_rows(ch_client, dfe_db)
    reload()
    assert _schedule_rows(ch_client, dfe_db) == rows

    # A hunt whose file can't be read keeps its row.
    (hunt_dir / "c.yaml").unlink()
    (hunt_dir / "c.yaml").mkdir()
    reload()
    assert set(read_schedule(ch_client, dfe_db)) == {"c"}
    assert due_count(ch_client, dfe_db) == 1


def test_a_runner_with_the_leveller_keeps_the_offset_it_learned(ch_client, dfe_db, tmp_path: Path):
    coord = ChCoordinator(ch_client, database=dfe_db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    settings = DFESettings(env="test")
    hunt_dir = tmp_path / "hunts"
    hunt_dir.mkdir()
    publisher = runner_cli._SchedulePublisher(ch_client, dfe_db, settings, ScheduleMode.AUTO_LEVEL)
    _hunt(hunt_dir, "a", interval="10m")
    publisher.publish(load_specs(hunt_dir))
    learned = phase_offset("a", 600) + 17
    write_offsets(ch_client, dfe_db, {"a": (600, learned)})

    _hunt(hunt_dir, "b", interval="10m")
    publisher.publish(load_specs(hunt_dir))

    schedule = read_schedule(ch_client, dfe_db)
    assert schedule["a"] == (600, learned)
    assert schedule["b"] == (600, phase_offset("b", 600))


def _clickhouse(dfe_db: str) -> ClickHouseSettings:
    """Enough budget for close() to outwait a publish, which ``tests/conftest.py`` cuts to 0.05 s."""
    return ClickHouseSettings(data_database=dfe_db, interactive_budget_seconds=30.0)


def _engine_registry(
    ch_client, dfe_db, tmp_path: Path, *, mode: ScheduleMode = ScheduleMode.SIMPLE
):
    """The engine's hunt registry as the API builds it, publishing into ``dfe_db``."""
    settings = DFESettings(env="test", clickhouse=_clickhouse(dfe_db))

    def publish(hunt_dir: Path) -> None:
        # A publish runs on its own thread and ch_client takes one query at a time.
        # close() waits for it, so the test never queries beside it.
        schedule = StoredHuntSchedule(
            settings, client=lambda: ch_client, rules_dir=tmp_path / "rules", mode=lambda: mode
        )
        schedule.publish(hunt_dir)
        schedule.close()

    return HuntConfigRegistry(hunts_directory=tmp_path / "hunts", on_change=publish)


def _stored(interval: str = "2s", *, enabled: bool | None = None) -> dict:
    config = {"schedule": {"interval": interval}, "query": "SELECT 1 WHERE {window}"}
    if enabled is not None:
        config["enabled"] = enabled
    return config


def test_an_engine_hunt_change_leaves_the_schedule_right_with_no_runner_running(
    ch_client, dfe_db, tmp_path: Path
):
    """No runner publishes at minReplicaCount 0, so each create, edit, disable and delete must."""
    ChCoordinator(ch_client, database=dfe_db).ensure_schema()
    registry = _engine_registry(ch_client, dfe_db, tmp_path)
    try:
        registry.save("a", _stored())
        registry.save("b", _stored())
        assert set(read_schedule(ch_client, dfe_db)) == {"a", "b"}
        assert due_count(ch_client, dfe_db) == 2

        registry.save("b", _stored(enabled=False))
        assert set(read_schedule(ch_client, dfe_db)) == {"a"}
        assert due_count(ch_client, dfe_db) == 1

        registry.save("b", _stored(enabled=True))
        registry.delete("a")
        assert set(read_schedule(ch_client, dfe_db)) == {"b"}
        assert due_count(ch_client, dfe_db) == 1

        registry.save("b", _stored("4s"))
        assert read_schedule(ch_client, dfe_db)["b"][0] == 4
        rows = _schedule_rows(ch_client, dfe_db)
        registry.save("b", _stored("4s"))
        assert _schedule_rows(ch_client, dfe_db) == rows
    finally:
        registry.close()


def test_an_engine_hunt_change_keeps_the_offset_the_smoother_learned(
    ch_client, dfe_db, tmp_path: Path
):
    ChCoordinator(ch_client, database=dfe_db).ensure_schema()
    registry = _engine_registry(ch_client, dfe_db, tmp_path, mode=ScheduleMode.AUTO_LEVEL)
    try:
        registry.save("a", _stored("10m"))
        learned = phase_offset("a", 600) + 17
        write_offsets(ch_client, dfe_db, {"a": (600, learned)})

        registry.save("b", _stored("10m"))
        registry.save("a", _stored("10m") | {"display_name": "A"})

        schedule = read_schedule(ch_client, dfe_db)
        assert schedule["a"] == (600, learned)
        assert schedule["b"] == (600, phase_offset("b", 600))
    finally:
        registry.close()


def test_a_publish_that_fails_lands_when_clickhouse_comes_back(
    ch_client, ch_params, dfe_db, tmp_path: Path
):
    """With the runner at zero nothing else writes the schedule, so the engine keeps trying."""
    ChCoordinator(ch_client, database=dfe_db).ensure_schema()
    settings = DFESettings(
        env="test",
        clickhouse=_clickhouse(dfe_db),
        hunts=HuntsSettings(runner_poll_seconds=0.2),
    )
    reachable = threading.Event()

    def client():
        if reachable.is_set():
            return ch_client
        return clickhouse_connect.get_client(host="127.0.0.1", port=1, connect_timeout=1)

    # The retry runs on its own thread, and a client takes one query at a time.
    reader = clickhouse_connect.get_client(**ch_params)
    schedule = StoredHuntSchedule(settings, client=client, rules_dir=tmp_path / "rules")
    registry = HuntConfigRegistry(hunts_directory=tmp_path / "hunts", on_change=schedule.publish)
    try:
        registry.save("a", _stored())
        assert read_schedule(reader, dfe_db) == {}

        reachable.set()
        deadline = time.monotonic() + 10
        while not read_schedule(reader, dfe_db) and time.monotonic() < deadline:
            time.sleep(0.1)

        assert set(read_schedule(reader, dfe_db)) == {"a"}
    finally:
        schedule.close()
        registry.close()
        reader.close()


def test_a_missing_hunt_directory_does_not_tombstone_the_schedule(
    ch_client, dfe_db, tmp_path: Path
):
    """An unreadable hunt directory is not an empty one: the hunts KEDA counts stay counted."""
    ChCoordinator(ch_client, database=dfe_db).ensure_schema()
    registry = _engine_registry(ch_client, dfe_db, tmp_path)
    try:
        registry.save("a", _stored())
    finally:
        registry.close()
    settings = DFESettings(env="test", clickhouse=_clickhouse(dfe_db))
    schedule = StoredHuntSchedule(settings, client=lambda: ch_client, rules_dir=tmp_path / "rules")

    schedule.publish(tmp_path / "gone")
    schedule.close()

    assert set(read_schedule(ch_client, dfe_db)) == {"a"}


@pytest.mark.parametrize("first", ["a", "b"])
def test_a_switch_of_schedule_mode_detects_every_row_once(
    ch_client, hunt_client, dfe_db, tmp_path: Path, first
):
    """Rows land before, during and after a switch each way, two runners seeing each
    switch a minute apart and in opposite orders."""
    hunt = f"switch_{uuid.uuid4().hex[:8]}"
    org = f"org-{uuid.uuid4().hex[:8]}"
    write_rule(tmp_path / "rules", f"{hunt}_rule", "isNotNull(_timestamp)")
    write_hunt(tmp_path / "hunts", hunt, f"{hunt}_rule", dfe_db, customers=[org])
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")
    hashed = phase_offset(hunt, 60)
    learned = (hashed + 25) % 48
    levelling = dict.fromkeys("ab", False)
    offsets_ran: set[int] = set()

    class _Worker(HuntWorker):
        def run(self, spec: HuntSpec, scheduled_start: int) -> int:
            offsets_ran.add(scheduled_start % 60)
            return super().run(spec, scheduled_start)

    class _Levelling:
        def maybe_cycle(self, _now: int, _specs: object) -> None:
            """The offsets are written by the switches below."""

    def _runner(name: str) -> HuntRunner:
        coord = ChCoordinator(
            ch_client,
            database=dfe_db,
            worker_id=name,
            sleep=lambda _s: None,
            monotonic=lambda: 0.0,
        )
        coord.ensure_schema()
        return HuntRunner(
            coord,
            _Worker(hunt_client, coord, overlap_seconds=300),
            specs,
            leveller=lambda: _Levelling() if levelling[name] else None,  # ty: ignore[invalid-argument-type]  # the runner calls only maybe_cycle
        )

    runners = [_runner("a"), _runner("b")]
    publish_schedule(ch_client, dfe_db, specs)
    second = "b" if first == "a" else "a"
    start = (int(time.time()) // 60 - 20) * 60
    switches = {
        start + 120: (first, True),
        start + 180: (second, True),
        start + 360: (second, False),
        start + 420: (first, False),
    }
    rows = 0
    for now in range(start, start + 600, 10):
        if now in switches:
            name, on = switches[now]
            levelling[name] = on
            write_offsets(ch_client, dfe_db, {hunt: (60, learned if on else hashed)})
        ch_client.command(
            f"INSERT INTO `{dfe_db}`.`main` (_timestamp_load, _timestamp, _org_id) "
            f"SELECT toDateTime64({now - 1}, 3), toDateTime64({now - 1}, 3), '{org}'"
        )
        rows += 1
        for runner in runners:
            runner.tick(now)
    for runner in runners:
        runner.tick(start + 720)

    detections, matched = ch_client.query(
        f"SELECT count(), uniqExact(matched_uuid) FROM `{dfe_db}`.detection "
        "WHERE hunt_name = {h:String}",
        parameters={"h": hunt},
    ).result_rows[0]
    assert (int(detections), int(matched)) == (rows, rows)
    assert offsets_ran == {hashed, learned}
