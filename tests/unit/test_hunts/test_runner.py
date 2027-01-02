#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_runner.py
#  Purpose:      Tests for hunt-runner load-spread, heartbeat and back-off
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Deterministic spread tests, the tick's heartbeat, and back-off."""

import itertools
from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from scalo.logger import logger

from dfe_engine.hunts.ch_coordinator import Lease, LeaseLostError
from dfe_engine.hunts.hunt_spec import HuntStatement, LoadedSpecs
from dfe_engine.hunts.rule_batches import HuntFaultError, HuntPausedError
from dfe_engine.hunts.runner import HuntFailures, HuntRunner
from dfe_engine.hunts.runner_cli import _ReloadingRunner
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics
from dfe_engine.hunts.schedule import next_due, phase_offset
from dfe_engine.hunts.spec_loader import checkout_of
from dfe_engine.hunts.worker import HuntWorker
from tests.support.recording_metrics import Observation
from tests.unit.test_hunts.test_rule_batches import RULE, _groups


def test_phase_offset_is_stable_and_within_window():
    a = phase_offset("hunt-a", 600)
    assert a == phase_offset("hunt-a", 600)  # stable across calls
    assert 0 <= a < int(600 * 0.8)


def test_phase_offset_spreads_distinct_hunts():
    offsets = {phase_offset(f"hunt-{i}", 600) for i in range(50)}
    # hash-based spread -> many distinct offsets across the window
    assert len(offsets) > 25


def test_next_due_is_future_and_within_interval():
    now = 1_000_000
    due = next_due("hunt-a", 600, now)
    assert due > now
    assert due - now <= 600


def test_latest_fire_is_this_interval_once_arrived_else_the_previous():
    from dfe_engine.hunts.schedule import current_fire, latest_fire

    # fire = boundary + stable offset. Owed from the moment now passes it
    fire = current_fire("h", 600, 1000)
    assert 600 <= fire < 1200
    assert latest_fire("h", 600, fire) == fire
    assert latest_fire("h", 600, fire - 1) == fire - 600


def test_a_hunt_whose_offset_falls_between_ticks_still_runs_every_interval():
    """A 15s poll ticking at :00/:15/:30/:45 never lands inside [46, 60)."""
    from dfe_engine.hunts.hunt_spec import HuntSpec

    hunt_id = "post-1682300-71da5fa4"
    assert phase_offset(hunt_id, 60) == 46
    coord = _WatermarkCoordinator()
    worker = _CountingWorker()
    spec = HuntSpec(hunt_id=hunt_id, interval_seconds=60, queries=["SELECT 1"])
    runner = HuntRunner(coord, worker, {hunt_id: spec}, cap=8)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    base = 1_789_027_260
    ticks = [base + minute * 60 + phase for minute in range(3) for phase in (0, 15, 30, 45)]
    for now in ticks:
        runner.tick(now)
    # Once per interval, never twice, and never zero.
    assert worker.runs == 3
    assert coord.watermarks[hunt_id] == base + 2 * 60 + 46 - 60


@pytest.mark.parametrize("fraction", [0.1, 0.5, 1.0])
def test_the_runner_fires_where_the_configured_phase_spread_puts_the_hunt(fraction):
    """The runner, publish_schedule and the API's next_due all take hunts.phase_spread_fraction."""
    from dfe_engine.hunts.hunt_spec import HuntSpec

    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    boundary = 600_000
    assert phase_offset("h", 600, fraction) != phase_offset("h", 600)
    coord = _WatermarkCoordinator()
    runner = HuntRunner(
        coord,  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
        _CountingWorker(),  # ty: ignore[invalid-argument-type]
        {"h": spec},
        cap=8,
        phase_fraction=fraction,
    )
    runner.tick(boundary + phase_offset("h", 600, fraction))
    assert coord.watermarks["h"] == boundary + phase_offset("h", 600, fraction)


class _RecordingCoordinator:
    """A coordinator that records call order and grants every claim."""

    def __init__(self, *, heartbeat_raises: bool = False, backlog_raises: bool = False) -> None:
        self.calls: list[str] = []
        self.beats: list[tuple[int, float]] = []
        self.marks: dict[tuple[str, str], int] = {}
        self.backlog = 0
        self._heartbeat_raises = heartbeat_raises
        self._backlog_raises = backlog_raises

    def heartbeat(self, now: int, poll_seconds: float) -> None:
        self.calls.append("heartbeat")
        if self._heartbeat_raises:
            raise RuntimeError("clickhouse is down")
        self.beats.append((now, poll_seconds))

    def backlog_count(self) -> int:
        self.calls.append("backlog_count")
        if self._backlog_raises:
            raise RuntimeError("clickhouse is down")
        return self.backlog

    def active_count(self, now: int) -> int:
        self.calls.append("active_count")
        return 0

    def pending_runs(self, now: int) -> dict[str, int]:
        self.calls.append("pending_runs")
        return {}

    def auto_disabled_hunts(self) -> dict[str, str]:
        return {}

    def get_watermark(self, hunt_id: str) -> int | None:
        return None

    def get_safe_horizon_mark(self, hunt_id: str, mark: str) -> int | None:
        return self.marks.get((hunt_id, mark))

    def pin_first_fire(self, hunt_id: str, fire: int) -> int:
        return self.marks.setdefault((hunt_id, "first_fire"), fire)

    def set_safe_horizon_mark(self, hunt_id: str, mark: str, value: int) -> None:
        self.marks[hunt_id, mark] = value

    def current_lease(self, hunt_id: str):
        return None

    def check_lease(self, hunt_id: str) -> None:
        """The hunt is this runner's for as long as the test runs."""

    def waiting_alert(self, hunt_id: str, fire: int) -> tuple[None, int]:
        """No row waits on an alert."""
        return None, self.now()

    def now(self) -> int:
        return 0

    def try_claim(self, hunt_id: str, fire: int, now: int | None = None) -> bool:
        self.calls.append("try_claim")
        return True

    def give_back(self, hunt_id: str, fire: int) -> None:
        self.calls.append("release")

    def record_run(self, hunt_id: str, fire: int, rows_written: int, **extra) -> None:
        """A failed fire's execution row, which most tests do not read."""

    @contextmanager
    def held(self, hunt_id: str, fire: int) -> Generator[None]:
        """The real coordinator's shape: the run, then the release whatever it raised."""
        self.calls.append("held")
        try:
            yield
        finally:
            self.give_back(hunt_id, fire)


class _WatermarkCoordinator(_RecordingCoordinator):
    """A coordinator whose watermark reaches the fire before the lease is released.

    That is the worker's order: it commits the watermark, then the runner releases.
    """

    def __init__(self) -> None:
        super().__init__()
        self.watermarks: dict[str, int] = {}
        # Whether the run now in hand fails, so its watermark stays where it was.
        self.fails = False

    def get_watermark(self, hunt_id: str) -> int | None:
        return self.watermarks.get(hunt_id)

    def give_back(self, hunt_id: str, fire: int) -> None:
        self.calls.append("release")
        if not self.fails:
            self.watermarks[hunt_id] = fire


class _PeerRanItCoordinator(_WatermarkCoordinator):
    """A peer runs the fire and releases it between this runner's watermark read and its claim."""

    def try_claim(self, hunt_id: str, fire: int, now: int | None = None) -> bool:
        self.calls.append("try_claim")
        self.watermarks[hunt_id] = fire
        return True


class _LeasedCoordinator(_RecordingCoordinator):
    """A coordinator whose hunt is already running under a live lease."""

    def current_lease(self, hunt_id: str) -> Lease:
        return Lease(hunt_id=hunt_id, owner="another-pod", fire=0, lease_until=2**40)

    def record_overrun(self, hunt_id: str) -> None:
        self.calls.append("record_overrun")


class _LosingCoordinator(_RecordingCoordinator):
    """A coordinator that loses every settle-window race to another worker."""

    def try_claim(self, hunt_id: str, fire: int, now: int | None = None) -> bool:
        self.calls.append("try_claim")
        return False


class _Worker:
    """A worker the safe horizon never holds, as one with no replicated table reads."""

    def hold_for_safe_horizon(self, spec, fire: int) -> bool:
        return False

    def fire_recorded(self, hunt_id: str, fire: int) -> bool:
        return False

    def retain(self, hunt_ids) -> None:
        """Keeps nothing by hunt."""

    def retry_alerts(self) -> None:
        """Owes no alert."""

    def failed_alert(self, spec, stopped: str | None) -> object | None:
        return None

    @contextmanager
    def alert_turn(self, hunt_id: str, fire: int) -> Generator[None]:
        yield

    def alert_kept(self, hunt_id: str) -> None:
        """Marks nothing."""


class _CountingWorker(_Worker):
    """A worker that runs nothing and only counts."""

    def __init__(self) -> None:
        self.runs = 0

    def run(self, spec, fire: int) -> None:
        self.runs += 1


class _Smoother:
    """A smoother stand-in that records its cycles and can refuse them."""

    def __init__(self, *, raises: bool = False) -> None:
        self.cycles: list[int] = []
        self._raises = raises

    def maybe_cycle(self, now: int, specs: dict) -> None:
        self.cycles.append(now)
        if self._raises:
            raise ConnectionError("refused")


class _LearnedCoordinator(_WatermarkCoordinator):
    """A coordinator whose hunt_schedule holds a learned offset for ``h`` on a 600 s interval."""

    def __init__(self, *, offset: int = 500, interval: int = 600, raises: bool = False) -> None:
        super().__init__()
        self._row = (interval, offset)
        self._raises = raises

    def schedule_offsets(self) -> dict[str, tuple[int, int]]:
        self.calls.append("schedule_offsets")
        if self._raises:
            raise ConnectionError("refused")
        return {"h": self._row}

    def move(self, offset: int) -> None:
        """The smoother wrote a new offset for ``h``."""
        self._row = (self._row[0], offset)


class _FireWorker(_Worker):
    """A worker recording the fire of every run."""

    def __init__(self) -> None:
        self.fires: list[int] = []

    def run(self, spec, fire: int) -> None:
        self.fires.append(fire)


_B = 600_000  # an interval boundary for a 600 s hunt


@pytest.mark.parametrize(
    ("ticks", "want_fires"),
    [
        pytest.param(
            [(_B + 300, None), (_B + 330, 360), (_B + 360, 360), (_B + 960, 360)],
            [_B + 300, _B + 360, _B + 960],
            id="moved_later_after_this_fire_ran_adds_one_short_window",
        ),
        pytest.param(
            [(_B + 100, None), (_B + 330, 360), (_B + 360, 360), (_B + 960, 360)],
            [_B - 240, _B + 360, _B + 960],
            id="moved_later_before_this_fire_ran_adds_one_short_window",
        ),
        pytest.param(
            [(_B + 100, None), (_B + 250, 240), (_B + 840, 240)],
            [_B + 240, _B + 840],
            id="moved_earlier_before_this_fire_ran_shortens_one_window",
        ),
        pytest.param(
            [(_B + 300, None), (_B + 330, 240), (_B + 840, 240)],
            [_B + 300, _B + 840],
            id="moved_earlier_after_this_fire_ran_lengthens_one_window",
        ),
    ],
)
def test_an_offset_move_keeps_coverage_contiguous_and_never_repeats_a_fire(ticks, want_fires):
    """Every window starts at the last watermark, so a move costs at most one short window."""
    from dfe_engine.hunts.hunt_spec import HuntSpec

    coord = _LearnedCoordinator(offset=300)
    coord.watermarks["h"] = _B - 300  # the previous interval's fire is done
    worker = _FireWorker()
    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    smoother = _Smoother()
    runner = HuntRunner(coord, worker, {"h": spec}, cap=8, leveller=lambda: smoother)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    watermark_before: list[int] = []
    for now, offset in ticks:
        if offset is not None:
            coord.move(offset)
        before = coord.watermarks["h"]
        ran = len(worker.fires)
        runner.tick(now)
        if len(worker.fires) > ran:
            watermark_before.append(before)

    assert worker.fires == want_fires
    assert worker.fires == sorted(set(worker.fires)), "a fire repeated or went backwards"
    # Each fire is past the watermark it started from: the window it covers is new rows.
    assert all(f > wm for f, wm in zip(worker.fires, watermark_before, strict=True))
    assert coord.watermarks["h"] == want_fires[-1]


class _HoldingWorker(_FireWorker):
    """A worker the safe horizon holds until *until*, which fails every run before *works* and its *failing*th run."""

    def __init__(self, *, until: int = 0, works: int = 0, failing: int = 0) -> None:
        super().__init__()
        self.now = 0
        self._until = until
        self._works = works
        self._failing = failing

    def hold_for_safe_horizon(self, spec, fire: int) -> bool:
        return self.now < self._until

    def run(self, spec, fire: int) -> None:
        fails = self.next_fails
        super().run(spec, fire)
        if fails:
            raise DatabaseError("Code: 60. UNKNOWN_TABLE")

    @property
    def next_fails(self) -> bool:
        return self.now < self._works or len(self.fires) + 1 == self._failing


_OFFSET = phase_offset("h", 600)
_DUE = _B + _OFFSET


@pytest.mark.parametrize("batched", [True, False], ids=["sigma", "hand-written"])
@pytest.mark.parametrize(
    ("watermark", "worker", "ticks", "fires"),
    [
        pytest.param(
            _DUE - 1800,
            _HoldingWorker(),
            [_DUE] * 4,
            [_DUE - 1200, _DUE],
            id="behind-its-watermark",
        ),
        pytest.param(None, _HoldingWorker(), [_DUE] * 2, [_DUE], id="new"),
        pytest.param(
            None,
            _HoldingWorker(until=_DUE + 1200),
            [_DUE, *[_DUE + 1200] * 4],
            [_DUE, _DUE + 1200],
            id="new-and-held",
        ),
        pytest.param(
            None,
            _HoldingWorker(works=_DUE + 1200),
            [_DUE, *[_DUE + 1200] * 4],
            [_DUE, _DUE, _DUE + 1200],
            id="new-and-failing",
        ),
        pytest.param(
            _DUE - 600 * 25,
            _HoldingWorker(),
            [_DUE] * 7,
            [_DUE - 600 * left for left in (24, 22, 18, 12, 6, 0)],
            id="an-hour-at-most",
        ),
        pytest.param(
            _DUE - 600 * 10,
            _HoldingWorker(failing=3),
            [_DUE] * 3 + [_DUE + 60] * 3,
            [_DUE - 600 * left for left in (9, 7, 3, 6, 4, 0)],
            id="one-again-after-a-failure",
        ),
    ],
)
def test_a_hunt_that_fell_behind_catches_up_from_its_last_position(
    batched, watermark, worker, ticks, fires
):
    """Twice the intervals after each fire that completes, and one after any that fails."""
    from copy import deepcopy

    from dfe_engine.hunts.hunt_spec import HuntSpec

    worker = deepcopy(worker)
    coord = _WatermarkCoordinator()
    if watermark is not None:
        coord.watermarks["h"] = watermark
    spec = HuntSpec(
        hunt_id="h",
        interval_seconds=600,
        batches=_groups([RULE]) if batched else [],
        queries=[] if batched else ["SELECT 1"],
    )
    failures = HuntFailures()

    for worker.now in ticks:
        # A reload of the specs builds the runner again around the same failures.
        runner = HuntRunner(coord, worker, {"h": spec}, cap=8, failures=failures)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
        coord.fails = worker.next_fails
        runner.tick(worker.now)

    assert worker.fires == fires
    if watermark is None:
        assert coord.marks["h", "first_fire"] == _DUE


@pytest.mark.parametrize("call", ["get_watermark", "try_claim", "pin_first_fire"])
def test_a_hunt_clickhouse_has_no_quorum_for_waits_and_the_rest_run(call, monkeypatch):
    from dfe_engine.hunts.hunt_spec import HuntSpec

    specs = {h: HuntSpec(hunt_id=h, interval_seconds=600, queries=["SELECT 1"]) for h in "abc"}
    coord, worker = _RecordingCoordinator(), _NamingWorker()
    real = getattr(coord, call)

    def refused(hunt_id, *args):
        if hunt_id == "b":
            raise DatabaseError("Code: 286. UNSATISFIED_QUORUM_FOR_PREVIOUS_WRITE")
        return real(hunt_id, *args)

    monkeypatch.setattr(coord, call, refused)

    assert HuntRunner(coord, worker, specs, cap=8).tick(_DUE) == 2  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    assert worker.ran == ["a", "c"]


def test_a_backlog_goes_on_where_it_stopped_across_a_reload():
    from dfe_engine.hunts.hunt_spec import HuntSpec
    from dfe_engine.hunts.runner_cli import _ReloadingRunner

    ids = ["a", "b", "c", "d"]
    specs = {h: HuntSpec(hunt_id=h, interval_seconds=600, queries=["SELECT 1"]) for h in ids}
    worker = _NamingWorker()
    runners = _ReloadingRunner(
        lambda: HuntRunner(_RecordingCoordinator(), worker, specs, cap=1),  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
        lambda: None,
    )

    for _ in ids:
        runners.tick(_DUE)
        runners.reload()

    assert worker.ran == ids


def test_a_reload_that_cannot_list_the_hunts_keeps_the_last_runner():
    built = iter([SimpleNamespace(next_hunt="", tick=lambda _now: "first")])

    def build() -> SimpleNamespace:
        for runner in built:
            return runner
        raise PermissionError(13, "Permission denied")

    runners = _ReloadingRunner(build, lambda: None)  # ty: ignore[invalid-argument-type]  # a stand-in carrying only what a tick and a reload use
    runners.reload()

    assert runners.tick(0) == "first"


@pytest.mark.parametrize(
    ("smoother", "coord", "want_offset"),
    [
        pytest.param(
            None, _LearnedCoordinator(), phase_offset("h", 600), id="off_fires_on_the_hash"
        ),
        pytest.param(_Smoother(), _LearnedCoordinator(), 500, id="on_fires_on_the_learned_offset"),
        pytest.param(
            _Smoother(),
            _LearnedCoordinator(interval=900),
            phase_offset("h", 600),
            id="on_but_the_interval_changed_falls_back_to_the_hash",
        ),
        pytest.param(
            _Smoother(),
            _LearnedCoordinator(raises=True),
            phase_offset("h", 600),
            id="on_but_the_table_is_unreadable_falls_back_to_the_hash",
        ),
    ],
)
def test_the_runner_fires_on_the_learned_offset_only_with_a_smoother_wired(
    smoother, coord, want_offset
):
    from dfe_engine.hunts.hunt_spec import HuntSpec

    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    runner = HuntRunner(coord, _CountingWorker(), {"h": spec}, cap=8, leveller=lambda: smoother)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    boundary = 600_000
    runner.tick(boundary + 599)
    assert coord.watermarks["h"] == boundary + want_offset
    assert ("schedule_offsets" in coord.calls) is (smoother is not None)


@pytest.mark.parametrize(
    "raises", [False, True], ids=["cycle_runs_after_the_fires", "a_failed_cycle_costs_no_runs"]
)
def test_the_smoother_cycles_once_per_tick_after_the_fires(raises):
    from dfe_engine.hunts.hunt_spec import HuntSpec

    smoother = _Smoother(raises=raises)
    coord = _LearnedCoordinator()
    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    runner = HuntRunner(coord, _CountingWorker(), {"h": spec}, cap=8, leveller=lambda: smoother)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    assert runner.tick(600_500) == 1
    assert smoother.cycles == [600_500]
    assert coord.calls.index("release") < len(coord.calls)


def _due_runner(
    coord, worker, *, poll_seconds: float = 15.0, metrics=None, failures=None
) -> tuple[HuntRunner, int]:
    """A runner holding one hunt, plus a *now* at which that hunt is due."""
    from dfe_engine.hunts.hunt_spec import HuntSpec

    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    # The fire is the interval boundary plus the hunt's stable offset, so a now on
    # that instant is due without any dependence on the real clock.
    now = 600_000 + phase_offset("h", 600)
    runner = HuntRunner(
        coord,
        worker,
        {"h": spec},
        cap=8,
        poll_seconds=poll_seconds,
        metrics=metrics,
        failures=failures,
    )
    return runner, now


def test_a_tick_beats_before_it_claims_anything():
    coord = _RecordingCoordinator()
    worker = _CountingWorker()
    runner, now = _due_runner(coord, worker, poll_seconds=30.0)
    assert runner.tick(now) == 1
    assert coord.calls[0] == "heartbeat"
    assert coord.calls.index("heartbeat") < coord.calls.index("try_claim")
    # The beat carries the tick's own clock and the cadence the runner was built on.
    assert coord.beats == [(now, 30.0)]


def test_a_tick_with_nothing_due_still_beats():
    coord = _RecordingCoordinator()
    runner = HuntRunner(coord, _CountingWorker(), {}, cap=8, poll_seconds=15.0)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    assert runner.tick(1000) == 0
    assert coord.beats == [(1000, 15.0)]


def test_a_failed_beat_does_not_cost_the_runs():
    coord = _RecordingCoordinator(heartbeat_raises=True)
    worker = _CountingWorker()
    runner, now = _due_runner(coord, worker)
    assert runner.tick(now) == 1
    assert worker.runs == 1


class _FailingWorker(_Worker):
    """A worker whose hunt raises, as a bad statement or a dropped table would."""

    def run(self, spec, fire: int) -> None:
        raise RuntimeError("clickhouse rejected the insert")


def test_a_tick_publishes_the_backlog_the_shim_scales_on(manager):
    coord = _RecordingCoordinator()
    coord.backlog = 4
    runner = HuntRunner(coord, _CountingWorker(), {}, cap=8, metrics=HuntRunnerMetrics(manager))  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    runner.tick(1000)

    assert manager.observed("hunt_backlog") == [Observation("hunt_backlog", {}, "set", 4)]


def test_a_runner_with_no_metrics_backend_does_not_query_the_backlog():
    """The backlog is another ClickHouse round trip per tick. Nothing reads it here."""
    coord = _RecordingCoordinator()
    runner = HuntRunner(coord, _CountingWorker(), {}, cap=8)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    runner.tick(1000)

    assert "backlog_count" not in coord.calls


def test_a_failed_backlog_read_costs_the_gauge_not_the_runs(manager):
    coord = _RecordingCoordinator(backlog_raises=True)
    worker = _CountingWorker()
    runner, now = _due_runner(coord, worker, metrics=HuntRunnerMetrics(manager))

    assert runner.tick(now) == 1
    assert worker.runs == 1
    assert manager.observed("hunt_backlog") == []


def test_a_claimed_fire_counts_a_won_claim_a_success_and_a_tick(manager):
    coord = _WatermarkCoordinator()
    runner, now = _due_runner(coord, _CountingWorker(), metrics=HuntRunnerMetrics(manager))

    assert runner.tick(now) == 1

    assert [o.labels for o in manager.observed("hunt_claims_total")] == [
        {"hunt_id": "h", "outcome": "won"}
    ]
    assert [o.labels["outcome"] for o in manager.observed("hunt_runs_total")] == ["success"]
    assert len(manager.observed("hunt_run_duration_seconds")) == 1
    assert len(manager.observed("hunt_tick_duration_seconds")) == 1


def test_a_failed_fire_counts_a_failure_and_logs_the_error(manager):
    coord = _RecordingCoordinator()
    runner, now = _due_runner(coord, _FailingWorker(), metrics=HuntRunnerMetrics(manager))
    captured: list = []
    handler_id = logger.add(captured.append, level="ERROR")
    try:
        assert runner.tick(now) == 0
    finally:
        logger.remove(handler_id)

    lines = [m for m in captured if "hunt fire failed" in m]
    assert len(lines) == 1
    extra = lines[0].record["extra"]
    assert extra["hunt_id"] == "h"
    assert "clickhouse rejected the insert" in extra["error"]
    assert [o.labels["outcome"] for o in manager.observed("hunt_runs_total")] == ["failure"]
    # The lease is still released, so the next tick can retry the fire.
    assert coord.calls.count("release") == 1


def test_a_deferred_fire_counts_an_overrun(manager):
    coord = _LeasedCoordinator()
    runner, now = _due_runner(coord, _CountingWorker(), metrics=HuntRunnerMetrics(manager))

    assert runner.tick(now) == 0

    assert manager.observed("hunt_overruns_total") == [
        Observation("hunt_overruns_total", {"hunt_id": "h"}, "inc", 1)
    ]


def test_a_lost_claim_is_recorded_as_lease_churn(manager):
    coord = _LosingCoordinator()
    runner, now = _due_runner(coord, _CountingWorker(), metrics=HuntRunnerMetrics(manager))

    assert runner.tick(now) == 0

    assert [o.labels for o in manager.observed("hunt_claims_total")] == [
        {"hunt_id": "h", "outcome": "lost"}
    ]
    assert manager.observed("hunt_runs_total") == []


def test_a_claim_won_on_a_fire_a_peer_already_ran_is_released_unrun(manager):
    coord = _PeerRanItCoordinator()
    worker = _CountingWorker()
    runner, now = _due_runner(coord, worker, metrics=HuntRunnerMetrics(manager))

    assert runner.tick(now) == 0

    assert worker.runs == 0
    assert coord.calls.count("release") == 1
    assert [o.labels for o in manager.observed("hunt_claims_total")] == [
        {"hunt_id": "h", "outcome": "already_run"}
    ]
    assert manager.observed("hunt_runs_total") == []


# -- A hunt that keeps failing backs off and logs on change, not on every tick --

POLL = 15
MISSING_TABLE = "Code: 60. DB::Exception: Table dfe.firewall does not exist. (UNKNOWN_TABLE)"


class _TableWorker(_Worker):
    """A worker whose hunt reads a table that exists only once ``table_exists`` is set."""

    def __init__(self, *, table_exists: bool = False, error: str = MISSING_TABLE) -> None:
        self.table_exists = table_exists
        self.error = error
        self.attempts = 0
        self.successes = 0

    def run(self, spec, fire: int) -> None:
        self.attempts += 1
        if not self.table_exists:
            raise DatabaseError(self.error)
        self.successes += 1


class _RequestedCoordinator(_RecordingCoordinator):
    """A coordinator holding an operator's run-now for the hunt."""

    def __init__(self, requested: dict[str, int]) -> None:
        super().__init__()
        self._requested = requested

    def pending_runs(self, now: int) -> dict[str, int]:
        return dict(self._requested)


def _exact(seconds: float) -> float:
    """No jitter, so a test can name the tick a retry lands on."""
    return seconds


def _ticks(runner: HuntRunner, worker: _TableWorker, start: int, count: int) -> list[int]:
    """Run ``count`` polls from ``start``. Returns the clock of each poll that attempted the hunt."""
    attempted: list[int] = []
    for now in range(start, start + count * POLL, POLL):
        before = worker.attempts
        runner.tick(now)
        if worker.attempts > before:
            attempted.append(now)
    return attempted


def _logged(level: str):
    """Collect what scalo's logger emits at or above ``level``."""
    captured: list = []
    return captured, logger.add(captured.append, level=level)


def test_a_hunt_over_a_missing_table_backs_off_instead_of_failing_every_poll():
    """One hour of 15 s polls was 240 attempts and 240 ERROR lines."""
    worker = _TableWorker()
    runner, now = _due_runner(_RecordingCoordinator(), worker, poll_seconds=POLL)
    captured, handler_id = _logged("WARNING")
    try:
        attempted = _ticks(runner, worker, now, 240)
    finally:
        logger.remove(handler_id)

    assert 2 <= len(attempted) <= 20
    assert len(captured) == 1
    extra = captured[0].record["extra"]
    assert extra["hunt_id"] == "h"
    assert extra["reason"] == "not_found"
    assert "UNKNOWN_TABLE" in extra["error"]


def test_a_missing_table_is_a_warning_and_any_other_failure_an_error():
    missing = _TableWorker()
    runner, now = _due_runner(
        _RecordingCoordinator(), missing, failures=HuntFailures(jitter=_exact)
    )
    broken = _TableWorker(error="Code: 62. DB::Exception: Syntax error. (SYNTAX_ERROR)")
    other, _ = _due_runner(_RecordingCoordinator(), broken, failures=HuntFailures(jitter=_exact))
    captured, handler_id = _logged("WARNING")
    try:
        runner.tick(now)
        other.tick(now)
    finally:
        logger.remove(handler_id)

    assert [m.record["level"].name for m in captured] == ["WARNING", "ERROR"]
    assert [m.record["extra"]["reason"] for m in captured] == ["not_found", "user_error"]


def test_the_back_off_doubles_from_its_first_step_up_to_its_cap():
    worker = _TableWorker()
    failures = HuntFailures(initial_seconds=30, max_seconds=120, jitter=_exact)
    runner, now = _due_runner(_RecordingCoordinator(), worker, failures=failures)

    attempted = _ticks(runner, worker, now, 60)

    gaps = [later - earlier for earlier, later in itertools.pairwise(attempted)]
    assert gaps[:3] == [30, 60, 120]
    assert set(gaps[3:]) == {120}


def test_a_fire_that_got_nearer_the_rules_at_fault_carries_on_after_the_first_wait():
    failures = HuntFailures(initial_seconds=30, max_seconds=600, jitter=_exact)
    waits = []
    for fault in (HuntFaultError, HuntFaultError, HuntPausedError, HuntPausedError):
        failures.failed("h", 0, 0, fault("tries that failed took 300s"))
        waits.append(failures.retry_at("h"))

    assert waits == [30, 60, 30, 30]


class _LeaselessWorker(_TableWorker):
    """A worker that finds its lease gone part way through a fire."""

    def run(self, spec, fire: int) -> None:
        raise LeaseLostError("another runner may have it")


def test_a_fire_that_lost_its_lease_sends_its_alert_and_leaves_the_peers_record_of_it():
    sent: list[object] = []

    class _Owing(_LeaselessWorker):
        def failed_alert(self, spec, stopped: str | None) -> object | None:
            return "stored matches"

        def send_unrecorded(self, spec, alert: object) -> None:
            sent.append(alert)

    coord = _RunRecordingCoordinator()
    failures = HuntFailures(jitter=_exact)
    runner, now = _due_runner(coord, _Owing(), failures=failures)

    runner.tick(now)

    assert coord.runs == []
    assert sent == ["stored matches"]
    assert failures.retry_at("h") is not None


def test_autodisable_off_in_settings_counts_nothing():
    from dfe_engine.settings import HuntAutodisableSettings, HuntsSettings

    off = HuntFailures.from_settings(
        HuntsSettings(autodisable=HuntAutodisableSettings(enabled=False, failures=1))
    )
    assert off.limit_tripped("h", 0, _code(241)) is None
    on = HuntFailures.from_settings(
        HuntsSettings(autodisable=HuntAutodisableSettings(enabled=True, failures=1))
    )
    assert on.limit_tripped("h", 0, _code(241)) == "resource_limit:241"


def test_the_back_off_takes_its_start_and_cap_from_the_hunts_settings():
    from dfe_engine.settings import HuntsSettings

    worker = _TableWorker()
    failures = HuntFailures.from_settings(
        HuntsSettings(failure_backoff_initial_seconds=45, failure_backoff_max_seconds=90),
        jitter=_exact,
    )
    runner, now = _due_runner(_RecordingCoordinator(), worker, failures=failures)

    attempted = _ticks(runner, worker, now, 60)

    gaps = [later - earlier for earlier, later in itertools.pairwise(attempted)]
    assert gaps[:2] == [45, 90]
    assert set(gaps[2:]) == {90}


def test_a_backed_off_hunt_runs_again_by_itself_once_its_table_exists(manager):
    worker = _TableWorker()
    failures = HuntFailures(initial_seconds=30, max_seconds=600, jitter=_exact)
    runner, now = _due_runner(
        _RecordingCoordinator(), worker, metrics=HuntRunnerMetrics(manager), failures=failures
    )
    _ticks(runner, worker, now, 120)  # 30 minutes of failures, well into the cap
    worker.table_exists = True
    created_at = now + 120 * POLL
    captured, handler_id = _logged("INFO")
    try:
        attempted = _ticks(runner, worker, created_at, 60)
    finally:
        logger.remove(handler_id)

    assert attempted, "the hunt never ran again once its table existed"
    # Back within one capped step of the table appearing, with no restart, and
    # then due on every poll again, as a hunt that never failed is.
    assert attempted[0] - created_at <= 600
    assert attempted == list(range(attempted[0], created_at + 60 * POLL, POLL))
    assert worker.successes == len(attempted)
    recovered = [m for m in captured if "hunt fire recovered" in m]
    assert len(recovered) == 1
    assert recovered[0].record["extra"]["failures"] >= 2
    assert failures.retry_at("h") is None


def test_an_operator_run_now_goes_through_the_back_off_once():
    worker = _TableWorker()
    failures = HuntFailures(initial_seconds=600, jitter=_exact)
    runner, now = _due_runner(_RecordingCoordinator(), worker, failures=failures)
    runner.tick(now)
    assert worker.attempts == 1

    requested, _ = _due_runner(_RequestedCoordinator({"h": now}), worker, failures=failures)
    requested.tick(now + POLL)
    assert worker.attempts == 2

    # The request stays pending while the hunt fails, so serving it on every poll
    # would be the per-poll retry again.
    requested.tick(now + 2 * POLL)
    assert worker.attempts == 2

    asked_again, _ = _due_runner(
        _RequestedCoordinator({"h": now + 3 * POLL}), worker, failures=failures
    )
    asked_again.tick(now + 3 * POLL)
    assert worker.attempts == 3


def test_a_hunt_still_failing_is_reminded_about_periodically_and_on_a_new_error():
    worker = _TableWorker()
    failures = HuntFailures(initial_seconds=30, max_seconds=60, reminder_seconds=600, jitter=_exact)
    runner, now = _due_runner(_RecordingCoordinator(), worker, failures=failures)
    captured, handler_id = _logged("WARNING")
    try:
        # Attempts at 0, 30, 90, then every 60 s: the one at 630 is the reminder.
        _ticks(runner, worker, now, 44)
        worker.error = "Code: 241. DB::Exception: Memory limit exceeded. (MEMORY_LIMIT_EXCEEDED)"
        # The attempt at 690 fails differently, so it is told at once. 750 is not.
        _ticks(runner, worker, now + 44 * POLL, 8)
    finally:
        logger.remove(handler_id)

    reasons = [m.record["extra"]["reason"] for m in captured]
    assert reasons == ["not_found", "not_found", "resource_limit"]
    assert [m.record["extra"]["failures"] for m in captured] == [1, 12, 13]


def test_failures_and_held_fires_are_counted_by_reason(manager):
    worker = _TableWorker()
    failures = HuntFailures(initial_seconds=60, jitter=_exact)
    runner, now = _due_runner(
        _RecordingCoordinator(), worker, metrics=HuntRunnerMetrics(manager), failures=failures
    )

    _ticks(runner, worker, now, 4)  # fails at 0, held at 15, 30 and 45

    assert manager.observed("hunt_fire_failures_total") == [
        Observation("hunt_fire_failures_total", {"hunt_id": "h", "reason": "not_found"}, "inc", 1)
    ]
    held = Observation("hunt_fires_held_total", {"hunt_id": "h"}, "inc", 1)
    assert manager.observed("hunt_fires_held_total") == [held, held, held]


def test_the_back_off_outlives_a_runner_rebuilt_on_a_spec_reload():
    """The CLI rebuilds the runner every few ticks. A rebuild must not reset the wait."""
    worker = _TableWorker()
    failures = HuntFailures(initial_seconds=600, jitter=_exact)
    first, now = _due_runner(_RecordingCoordinator(), worker, failures=failures)
    first.tick(now)

    rebuilt, _ = _due_runner(_RecordingCoordinator(), worker, failures=failures)
    rebuilt.tick(now + POLL)

    assert worker.attempts == 1


def test_a_hunt_that_leaves_the_specs_is_forgotten():
    worker = _TableWorker()
    failures = HuntFailures(initial_seconds=600, jitter=_exact)
    runner, now = _due_runner(_RecordingCoordinator(), worker, failures=failures)
    runner.tick(now)
    assert failures.retry_at("h") is not None

    HuntRunner(_RecordingCoordinator(), worker, {}, failures=failures)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    assert failures.retry_at("h") is None


class _NamingWorker(_Worker):
    """A worker that records which hunt each run was for, and can fail every run."""

    def __init__(self, *, fails: bool = False) -> None:
        self.ran: list[str] = []
        self._fails = fails

    def run(self, spec, fire: int) -> None:
        self.ran.append(spec.hunt_id)
        if self._fails:
            raise RuntimeError("clickhouse refused the query")


@pytest.mark.parametrize("fails", [False, True], ids=["runs-succeed", "runs-fail"])
def test_hunts_past_the_cap_take_their_turn_on_the_next_ticks(fails):
    """Three hunts always due under a cap of one: each runs once in three ticks, one a tick."""
    from dfe_engine.hunts.hunt_spec import HuntSpec

    ids = ["a", "b", "c"]
    specs = {h: HuntSpec(hunt_id=h, interval_seconds=600, queries=["SELECT 1"]) for h in ids}
    worker = _NamingWorker(fails=fails)
    runner = HuntRunner(_RecordingCoordinator(), worker, specs, cap=1)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    for tick in range(3):
        runner.tick(600_000 + tick * 600)
        assert len(worker.ran) == tick + 1, worker.ran

    assert sorted(worker.ran) == ids


def _code(code: int) -> Exception:
    """A driver-style error carrying a ClickHouse ``Code: NNN``."""
    says = "Query memory limit exceeded" if code == 241 else "boom"
    return Exception(f"Code: {code}. DB::Exception: {says}")


@pytest.mark.parametrize(
    ("failures", "window", "hits", "want"),
    [
        pytest.param(
            3, 3600, [(0, 241), (10, 241), (20, 241)], "resource_limit:241", id="k_hits_in_window"
        ),
        pytest.param(3, 3600, [(0, 241), (10, 241)], None, id="under_k"),
        pytest.param(
            3, 60, [(0, 241), (10, 241), (120, 241)], None, id="old_hits_fall_out_of_the_window"
        ),
        pytest.param(
            3,
            3600,
            [(0, 241), (10, 307), (20, 158)],
            "resource_limit:158",
            id="too_many_rows_and_bytes_count",
        ),
        pytest.param(1, 3600, [(0, 201)], None, id="a_quota_shared_with_other_hunts_does_not"),
        pytest.param(3, 3600, [(0, 62), (10, 62), (20, 62)], None, id="syntax_errors_never_count"),
        pytest.param(
            3, 3600, [(0, 516), (10, 241), (20, 241)], None, id="an_auth_failure_is_not_a_hit"
        ),
        pytest.param(0, 3600, [(0, 241), (10, 241), (20, 241)], None, id="autodisable_off"),
        pytest.param(
            2, 60, [(0, 241), (60, 241)], "resource_limit:241", id="a_hit_on_the_window_edge_counts"
        ),
        pytest.param(2, 60, [(0, 241), (61, 241)], None, id="one_past_the_edge_does_not"),
    ],
)
def test_limit_tripped_counts_only_resource_limits_inside_the_window(failures, window, hits, want):
    tracker = HuntFailures(autodisable_failures=failures, autodisable_window=window)
    reasons = [tracker.limit_tripped("h", now, _code(code)) for now, code in hits]
    assert reasons[-1] == want
    assert all(r is None for r in reasons[:-1])


def test_a_load_that_could_not_read_a_hunt_keeps_what_is_known_of_it():
    class KeepingWorker(_Worker):
        kept: set[str]

        def retain(self, hunt_ids) -> None:
            self.kept = set(hunt_ids)

    failures = HuntFailures(jitter=lambda w: w, autodisable_failures=2)
    assert failures.limit_tripped("h", 0, _code(241)) is None
    failures.failed("h", 0, 0, _code(241))
    statement = HuntStatement(sql="SELECT 1")
    failures.rule_ran("h", statement, 0, 600, "too heavy")
    failures.unrecorded_stops["h"] = ("resource_limit:241", 0)
    specs = LoadedSpecs()
    specs.unread.add("h")
    worker = KeepingWorker()

    HuntRunner(_RecordingCoordinator(), worker, specs, failures=failures)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    assert worker.kept == {"h"}
    assert failures.retry_at("h") is not None
    assert failures.rule_rest("h", statement) is not None
    assert failures.unrecorded_stops == {"h": ("resource_limit:241", 0)}
    assert failures.limit_tripped("h", 1, _code(241)) == "resource_limit:241"


def test_a_tripped_hunt_starts_its_count_again():
    tracker = HuntFailures(autodisable_failures=2, autodisable_window=3600)
    assert tracker.limit_tripped("h", 0, _code(241)) is None
    assert tracker.limit_tripped("h", 1, _code(241)) == "resource_limit:241"
    assert tracker.limit_tripped("h", 2, _code(241)) is None
    tracker.retain({})
    assert tracker.limit_tripped("h", 3, _code(241)) is None


class _StoppingCoordinator(_RecordingCoordinator):
    """A coordinator whose hunt_state lists auto-disabled hunts and records new ones."""

    def __init__(self, disabled: dict[str, str] | None = None, *, raises: bool = False) -> None:
        super().__init__()
        self.disabled = dict(disabled or {})
        self.recorded: list[tuple[str, str, int]] = []
        self.runs: list[dict] = []
        self.cleared: dict[str, int] = {}
        self._raises = raises

    def stop_cleared_at(self, hunt_id: str) -> int | None:
        return self.cleared.get(hunt_id)

    def record_run(self, hunt_id: str, fire: int, rows_written: int, **extra) -> None:
        self.runs.append(extra)

    def auto_disabled_hunts(self) -> dict[str, str]:
        if self._raises:
            raise ConnectionError("refused")
        return dict(self.disabled)

    def record_auto_disable(self, hunt_id: str, reason: str, now: int) -> None:
        self.recorded.append((hunt_id, reason, now))
        self.disabled[hunt_id] = reason


class _LimitWorker(_Worker):
    """A worker whose every fire trips the ClickHouse memory limit."""

    def __init__(self) -> None:
        self.runs = 0

    def run(self, spec, fire: int) -> None:
        self.runs += 1
        raise Exception("Code: 241. DB::Exception: Query memory limit exceeded")

    def failed_alert(self, spec, stopped: str | None) -> object | None:
        return stopped and f"stopped: {stopped}"

    def joined_alert(self, spec, fire: int, alert: object) -> object:
        return alert


def test_an_auto_disabled_hunt_in_hunt_state_is_never_fired():
    from dfe_engine.hunts.hunt_spec import HuntSpec

    coord = _StoppingCoordinator({"h": "resource_limit:241"})
    worker = _CountingWorker()
    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    runner = HuntRunner(coord, worker, {"h": spec}, cap=8)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    runner.tick(600_000 + phase_offset("h", 600))
    assert worker.runs == 0


def test_k_resource_limit_failures_stop_the_hunt_record_it_and_alert():
    from dfe_engine.hunts.hunt_spec import HuntSpec

    coord = _StoppingCoordinator()
    worker = _LimitWorker()
    failures = HuntFailures(
        initial_seconds=0,
        max_seconds=0,
        jitter=lambda w: 0.0,
        autodisable_failures=2,
        autodisable_window=3600,
    )
    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    runner = HuntRunner(coord, worker, {"h": spec}, cap=8, failures=failures)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    fire = 600_000 + phase_offset("h", 600)
    runner.tick(fire)
    runner.tick(fire + 1)
    assert worker.runs == 2
    assert coord.recorded == [("h", "resource_limit:241", fire + 1)]
    # In the one write of the failed fire's row, and only for the fire that tripped it.
    assert [run["alert"] for run in coord.runs] == [None, "stopped: resource_limit:241"]
    # Stopped: the next tick fires nothing, even with the back-off at zero.
    runner.tick(fire + 2)
    assert worker.runs == 2


def test_an_unreadable_hunt_state_keeps_this_runners_own_stops():
    from dfe_engine.hunts.hunt_spec import HuntSpec

    coord = _StoppingCoordinator()
    worker = _LimitWorker()
    failures = HuntFailures(
        initial_seconds=0,
        max_seconds=0,
        jitter=lambda w: 0.0,
        autodisable_failures=1,
        autodisable_window=3600,
    )
    spec = HuntSpec(hunt_id="h", interval_seconds=600, queries=["SELECT 1"])
    runner = HuntRunner(coord, worker, {"h": spec}, cap=8, failures=failures)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    fire = 600_000 + phase_offset("h", 600)
    runner.tick(fire)
    assert coord.recorded[0][0] == "h"
    coord._raises = True
    runner.tick(fire + 1)
    assert worker.runs == 1


class _ReadOnlyState(_StoppingCoordinator):
    """A hunt_state that refuses writes until *writable*."""

    writable = False

    def record_auto_disable(self, hunt_id: str, reason: str, now: int) -> None:
        if not self.writable:
            raise DatabaseError("read only")
        super().record_auto_disable(hunt_id, reason, now)


@pytest.mark.parametrize(
    ("cleared_after", "runs", "recorded"),
    [(1, 2, 0), (-1, 1, 1)],
    ids=["cleared_since_the_stop", "cleared_before_the_stop"],
)
def test_an_unrecorded_stop_gives_way_only_to_a_newer_clear(cleared_after, runs, recorded):
    coord, worker = _ReadOnlyState(), _LimitWorker()
    failures = HuntFailures(
        initial_seconds=0, max_seconds=0, jitter=lambda _w: 0.0, autodisable_failures=1
    )
    runner, now = _due_runner(coord, worker, failures=failures)
    runner.tick(now)

    coord.cleared["h"] = now + cleared_after
    coord.writable = True
    # The re-run fails and trips again, which is recorded as a stop of its own.
    runner.tick(now + 1)

    assert worker.runs == runs
    assert [at for _, _, at in coord.recorded] == [now + 1 if recorded == 0 else now]


def test_an_auto_disable_hunt_state_refused_holds_and_is_written_again():
    coord, worker = _ReadOnlyState(), _LimitWorker()
    failures = HuntFailures(initial_seconds=0, jitter=lambda _w: 0.0, autodisable_failures=1)
    runner, now = _due_runner(coord, worker, failures=failures)
    runner.tick(now)

    # A reload builds a new runner on the same failure record.
    reloaded, _ = _due_runner(coord, worker, failures=failures)
    reloaded.tick(now + 1)
    coord.writable = True
    reloaded.tick(now + 2)

    assert worker.runs == 1
    assert coord.recorded == [("h", "resource_limit:241", now)]


def test_a_moved_checkout_is_reloaded_before_the_next_tick(tmp_path):
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    link = tmp_path / "hunts"
    link.symlink_to(tmp_path / "one")
    loaded: list[str] = []

    def build() -> SimpleNamespace:
        name = link.resolve().name
        loaded.append(name)
        return SimpleNamespace(next_hunt="", tick=lambda _now: name)

    runners = _ReloadingRunner(build, lambda: None, partial(checkout_of, link))  # ty: ignore[invalid-argument-type]  # a stand-in carrying only what a tick and a reload use
    assert runners.tick(0) == "one"
    (tmp_path / "next").symlink_to(tmp_path / "two")
    (tmp_path / "next").replace(link)

    assert runners.tick(1) == "two"
    assert runners.tick(2) == "two"
    assert loaded == ["one", "two"]


class _RunRecordingCoordinator(_RecordingCoordinator):
    """A coordinator that keeps each execution row the runner stores."""

    def __init__(self) -> None:
        super().__init__()
        self.runs: list[dict] = []

    def record_run(self, hunt_id: str, fire: int, rows_written: int, **extra) -> None:
        self.calls.append("record_run")
        self.runs.append({"hunt_id": hunt_id, "rows_written": rows_written, **extra})


@pytest.mark.parametrize(
    ("server", "stored"),
    [
        pytest.param(
            "Code: 60. DB::Exception: Unknown table. (UNKNOWN_TABLE)",
            "Code: 60. DB::Exception: Unknown table. (UNKNOWN_TABLE)",
            id="names-only",
        ),
        pytest.param(
            "Code: 36. DB::Exception: Invalid text 'held back'. (BAD_ARGUMENTS)",
            "ClickHouse stopped with BAD_ARGUMENTS (code 36) on a value it read from a row or "
            "was given; the engine log has the reason",
            id="may-quote-a-row",
        ),
        pytest.param(
            f"Code: 60. DB::Exception: Unknown table {'t' * 3000}. (UNKNOWN_TABLE)",
            f"Code: 60. DB::Exception: Unknown table {'t' * 3000}. (UNKNOWN_TABLE)",
            id="left-for-the-row-to-cut",
        ),
    ],
)
def test_a_failed_fire_stores_only_what_a_caller_may_read(server, stored):
    coord = _RunRecordingCoordinator()
    worker = _TableWorker(
        error=(
            f"Received ClickHouse exception, code: 1, server response: {server} "
            "(for url http://clickhouse.internal:8123)"
        )
    )
    runner, now = _due_runner(coord, worker, failures=HuntFailures(jitter=_exact))

    runner.tick(now)

    assert [(run["status"], run["error"]) for run in coord.runs] == [("failed", stored)]


@pytest.mark.parametrize("renews", [True, False], ids=["its_run_failed", "its_lease_cant_renew"])
def test_a_failed_fire_is_recorded_before_its_hunt_is_released(renews):
    from dfe_engine.hunts.hunt_spec import HuntSpec

    class _Coordinator(_RunRecordingCoordinator):
        def held(self, hunt_id: str, fire: int):
            if hunt_id == "bad" and not renews:
                raise RuntimeError("can't start new thread")
            return super().held(hunt_id, fire)

    class _BadFails(_CountingWorker):
        def run(self, spec, fire: int) -> None:
            if spec.hunt_id == "bad":
                raise DatabaseError(MISSING_TABLE)
            super().run(spec, fire)

    coord, worker = _Coordinator(), _BadFails()
    specs = {
        name: HuntSpec(hunt_id=name, interval_seconds=600, queries=["SELECT 1"])
        for name in ("bad", "good")
    }

    ran = HuntRunner(coord, worker, specs, cap=8).tick(600_000)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    assert (ran, worker.runs) == (1, 1)
    assert [(run["hunt_id"], run["status"]) for run in coord.runs] == [("bad", "failed")]
    ends = [call for call in coord.calls if call in ("record_run", "release")]
    assert ends == ["record_run", "release", "release"]


def test_an_alert_that_cant_be_written_costs_neither_the_failure_nor_the_stop():
    def over_memory(*_args, **_kwargs):
        raise DatabaseError("Code: 241. DB::Exception: Query memory limit exceeded")

    def unwritten(*_args, **_kwargs):
        raise RuntimeError("no template")

    coord = _StoppingCoordinator()
    worker = HuntWorker(
        SimpleNamespace(command=over_memory),
        coord,  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
        notifier=SimpleNamespace(compose=unwritten, compose_auto_disabled=unwritten),  # ty: ignore[invalid-argument-type]
        safe_horizon=False,
    )
    failures = HuntFailures(jitter=_exact, autodisable_failures=1)
    runner, now = _due_runner(coord, worker, failures=failures)

    assert runner.tick(now) == 0

    assert [(run["status"], run["alert"]) for run in coord.runs] == [("failed", None)]
    assert [reason for _hunt, reason, _now in coord.recorded] == ["resource_limit:241"]
