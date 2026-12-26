#  Project:      dfe-engine
#  File:         tests/integration/test_hunt_run_visibility.py
#  Purpose:      Run-now and the last run's row count, on real ClickHouse
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the runner records about a run, and what the API can read back.

Two claims, both against a live ClickHouse because the whole point is that the
coordination tables carry this and nothing else does:

- the INSERT's row count survives the run and comes back per hunt, and a run that
  matched nothing is reported as 0 rather than as a hunt that never ran
- a run queued through the coordination state is claimed by the NEXT tick, with no
  push and no listener, even though the hunt's own schedule says it is done for
  this interval

The read model here is the same call the hunts list makes, so what the page would
show is what is asserted.
"""

from __future__ import annotations

import time
import uuid

import pytest
from common.hunt_files import write_hunt, write_rule

from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.run_status import read_hunt_executions, read_run_status
from dfe_engine.hunts.runner import HuntRunner
from dfe_engine.hunts.schedule import current_fire
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.yaml_utils import yaml_dump_string, yaml_load


@pytest.fixture
def scratch_db(ch_client, dfe_db):
    """``dfe_db`` plus a scratch source and target table for the direct query here."""
    ch_client.command(
        f"CREATE TABLE `{dfe_db}`.src (timestamp_load Int64, ev String) "
        "ENGINE = MergeTree ORDER BY timestamp_load"
    )
    ch_client.command(f"CREATE TABLE `{dfe_db}`.tgt (ev String) ENGINE = MergeTree ORDER BY ev")
    return dfe_db


def _spec(hunt_id: str, db: str) -> HuntSpec:
    return HuntSpec(
        hunt_id=hunt_id,
        interval_seconds=600,
        queries=[f"INSERT INTO `{db}`.tgt SELECT ev FROM `{db}`.src WHERE {{window}}"],
        timestamp_field="timestamp_load",
    )


def _coord(ch_client, db: str) -> ChCoordinator:
    coord = ChCoordinator(ch_client, database=db, sleep=lambda _s: None, monotonic=lambda: 0.0)
    coord.ensure_schema()
    return coord


def test_the_row_count_a_run_wrote_is_recorded_and_read_back(ch_client, scratch_db):
    hunt = f"rows_{uuid.uuid4().hex[:8]}"
    coord = _coord(ch_client, scratch_db)
    runner = HuntRunner(coord, HuntWorker(ch_client, coord), {hunt: _spec(hunt, scratch_db)}, cap=4)

    fire = current_fire(hunt, 600, 5_000_000)
    ch_client.command(
        f"INSERT INTO `{scratch_db}`.src (timestamp_load, ev) VALUES "
        f"({fire - 100},'a'),({fire - 50},'b'),({fire - 5000},'too-old')"
    )
    assert runner.tick(fire + 1) == 1

    status = read_run_status(ch_client, scratch_db, [hunt], now=fire + 1)[hunt]
    # Two rows in the window, and the third outside it, so this is the INSERT's own
    # count rather than the table's.
    assert status.last_run_rows == 2
    assert status.last_run == fire
    assert status.running is False
    assert status.run_requested is False


def test_a_run_that_matched_nothing_reads_as_zero_not_as_never_run(ch_client, scratch_db):
    hunt = f"quiet_{uuid.uuid4().hex[:8]}"
    coord = _coord(ch_client, scratch_db)
    runner = HuntRunner(coord, HuntWorker(ch_client, coord), {hunt: _spec(hunt, scratch_db)}, cap=4)

    fire = current_fire(hunt, 600, 5_000_000)
    before = read_run_status(ch_client, scratch_db, [hunt], now=fire)[hunt]
    assert before.last_run is None
    assert before.last_run_rows is None

    assert runner.tick(fire + 1) == 1  # source is empty for this window
    after = read_run_status(ch_client, scratch_db, [hunt], now=fire + 1)[hunt]
    assert after.last_run == fire
    assert after.last_run_rows == 0


def test_a_queued_run_is_claimed_by_the_next_tick(ch_client, scratch_db):
    hunt = f"runnow_{uuid.uuid4().hex[:8]}"
    coord = _coord(ch_client, scratch_db)
    runner = HuntRunner(coord, HuntWorker(ch_client, coord), {hunt: _spec(hunt, scratch_db)}, cap=4)

    fire = current_fire(hunt, 600, 5_000_000)
    assert runner.tick(fire + 1) == 1
    # This interval's fire is done, so the schedule alone has nothing left to run.
    assert runner.tick(fire + 2) == 0

    requested = fire + 3
    coord.request_run(hunt, requested)
    assert coord.pending_runs(requested)[hunt] == requested
    assert read_run_status(ch_client, scratch_db, [hunt], now=requested)[hunt].run_requested is True

    ch_client.command(
        f"INSERT INTO `{scratch_db}`.src (timestamp_load, ev) VALUES ({fire + 1},'adhoc')"
    )
    # No push and no restart: the next ordinary tick finds the request and runs it.
    assert runner.tick(requested + 1) == 1
    assert coord.get_watermark(hunt) == requested

    rows = ch_client.query(f"SELECT ev FROM `{scratch_db}`.tgt").result_rows
    assert [r[0] for r in rows] == ["adhoc"]
    status = read_run_status(ch_client, scratch_db, [hunt], now=requested + 1)[hunt]
    assert status.last_run == requested
    assert status.last_run_rows == 1
    # The request is served, so it must not be claimed a second time.
    assert coord.pending_runs(requested + 1) == {}
    assert runner.tick(requested + 2) == 0


def test_the_too_aggressive_flag_reaches_the_read_model(ch_client, scratch_db):
    hunt = f"late_{uuid.uuid4().hex[:8]}"
    coord = _coord(ch_client, scratch_db)
    coord.record_overrun(hunt)
    status = read_run_status(ch_client, scratch_db, [hunt], now=5_000_000)[hunt]
    assert status.too_aggressive is True
    assert status.overrun_count == 1


def test_a_failed_run_now_stays_queued_until_a_fire_succeeds(ch_client, scratch_db):
    """A run-now that fails is listed as a failed fire and served again after the back-off."""
    from dfe_engine.hunts.run_status import read_hunt_executions
    from dfe_engine.hunts.runner import HuntFailures

    hunt = f"retry_{uuid.uuid4().hex[:8]}"
    coord = _coord(ch_client, scratch_db)
    spec = HuntSpec(
        hunt_id=hunt,
        interval_seconds=600,
        queries=[
            f"INSERT INTO `{scratch_db}`.tgt SELECT ev FROM `{scratch_db}`.late WHERE {{window}}"
        ],
        timestamp_field="timestamp_load",
    )
    failures = HuntFailures(initial_seconds=30, jitter=lambda wait: wait)
    runner = HuntRunner(coord, HuntWorker(ch_client, coord), {hunt: spec}, cap=4, failures=failures)

    fire = current_fire(hunt, 600, 5_000_000)
    coord.set_watermark(hunt, fire)
    requested = fire + 3
    coord.request_run(hunt, requested)

    # The source table does not exist yet, so the run-now fails.
    assert runner.tick(requested + 1) == 0
    assert coord.pending_runs(requested + 1) == {hunt: requested}
    status = read_run_status(ch_client, scratch_db, [hunt], now=requested + 1)[hunt]
    assert status.run_requested is True
    executions, total = read_hunt_executions(ch_client, scratch_db, hunt, limit=10, offset=0)
    assert total == 1
    assert executions[0].fire == requested
    assert executions[0].status == "failed"
    assert "late" in executions[0].error

    # Inside the back-off the same request is not served again.
    assert runner.tick(requested + 2) == 0

    ch_client.command(
        f"CREATE TABLE `{scratch_db}`.late (timestamp_load Int64, ev String) "
        "ENGINE = MergeTree ORDER BY timestamp_load"
    )
    assert runner.tick(requested + 40) == 1
    assert coord.pending_runs(requested + 40) == {}
    executions, total = read_hunt_executions(ch_client, scratch_db, hunt, limit=10, offset=0)
    assert total == 1
    assert executions[0].status == "completed"
    assert executions[0].error == ""


def test_a_failed_run_now_a_later_fire_passes_is_no_longer_queued(ch_client, scratch_db):
    """The status reads the runner's own pending set, so a passed request is not shown queued."""
    from dfe_engine.hunts.runner import HuntFailures

    hunt = f"passed_{uuid.uuid4().hex[:8]}"
    coord = _coord(ch_client, scratch_db)
    spec = HuntSpec(
        hunt_id=hunt,
        interval_seconds=600,
        queries=[
            f"INSERT INTO `{scratch_db}`.tgt SELECT ev FROM `{scratch_db}`.gone WHERE {{window}}"
        ],
        timestamp_field="timestamp_load",
    )
    failures = HuntFailures(initial_seconds=30, jitter=lambda wait: wait)
    runner = HuntRunner(coord, HuntWorker(ch_client, coord), {hunt: spec}, cap=4, failures=failures)

    fire = current_fire(hunt, 600, 5_000_000)
    coord.set_watermark(hunt, fire)
    requested = fire + 3
    coord.request_run(hunt, requested)
    assert runner.tick(requested + 1) == 0
    assert read_run_status(ch_client, scratch_db, [hunt], now=requested + 1)[hunt].run_requested

    ch_client.command(
        f"CREATE TABLE `{scratch_db}`.gone (timestamp_load Int64, ev String) "
        "ENGINE = MergeTree ORDER BY timestamp_load"
    )
    # The next scheduled fire runs and its watermark passes the request's fire.
    later = fire + 600 + 1
    assert runner.tick(later) == 1
    watermark = coord.get_watermark(hunt)
    assert watermark is not None
    assert watermark > requested

    assert coord.pending_runs(later) == {}
    assert read_run_status(ch_client, scratch_db, [hunt], now=later)[hunt].run_requested is False


@pytest.mark.parametrize("sibling", [True, False], ids=["beside-another", "alone"])
def test_a_skipped_rule_says_why_on_its_hunts_fires(
    ch_client, dfe_db, tmp_path, hunt_client, sibling
):
    """A stored rule on the org column runs nothing. The rule beside it runs, and the fire names the skipped one."""
    hunt = f"skip_{uuid.uuid4().hex[:8]}"
    write_rule(tmp_path / "rules", "runs", "_json.kind = 'seen'")
    write_rule(tmp_path / "rules", "by_org", "_org_id = 'acme'")
    write_hunt(tmp_path / "hunts", hunt, "by_org", dfe_db)
    if sibling:
        path = tmp_path / "hunts" / f"{hunt}.yaml"
        rules = [{"rule_name": "by_org"}, {"rule_name": "runs"}]
        path.write_text(yaml_dump_string(yaml_load(path) | {"rules": rules}), encoding="utf-8")
    fire = current_fire(hunt, 60, int(time.time()))
    ch_client.command(
        f"INSERT INTO `{dfe_db}`.`main` (_timestamp_load, _timestamp, _org_id, _json) "
        f"SELECT toDateTime64({fire - 5}, 3), toDateTime64({fire - 5}, 3), 'acme', "
        '\'{"kind":"seen"}\' FROM numbers(3)'
    )
    specs = load_specs(tmp_path / "hunts", rules_dir=tmp_path / "rules")
    coord = _coord(ch_client, dfe_db)

    HuntRunner(coord, HuntWorker(hunt_client, coord), specs, cap=4).tick(fire + 1)

    [shown], _ = read_hunt_executions(ch_client, dfe_db, hunt, limit=5, offset=0)
    ran = ("completed", 3) if sibling else ("failed", 0)
    assert (shown.status, shown.rows_returned) == ran, shown.error
    assert "rule by_org did not run: " in shown.error
    assert "may not name _org_id" in shown.error
    assert coord.get_watermark(hunt) == (fire if sibling else None)


def test_a_hunt_the_runner_refuses_says_so_until_a_fire_completes(
    ch_client, dfe_db, tmp_path, hunt_client
):
    hunt = f"refused_{uuid.uuid4().hex[:8]}"
    rules, hunts = tmp_path / "rules", tmp_path / "hunts"
    write_rule(rules, "aliased", "_json.kind = 'seen' AS kept_private")
    write_hunt(hunts, hunt, "aliased", dfe_db)
    coord = _coord(ch_client, dfe_db)
    fire = current_fire(hunt, 60, int(time.time()))

    def tick(at: int) -> str:
        worker = HuntWorker(hunt_client, coord)
        HuntRunner(coord, worker, load_specs(hunts, rules_dir=rules), cap=4).tick(at)
        return read_run_status(ch_client, dfe_db, [hunt], now=at)[hunt].error

    refused = tick(fire + 1)

    assert "refused rule aliased" in refused
    assert "kept_private" not in refused

    write_rule(rules, "aliased", "_json.kind = 'seen'")

    assert tick(fire + 61) == ""
