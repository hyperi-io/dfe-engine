#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_worker_reporting.py
#  Purpose:      The one line and the one counter a completed fire leaves behind
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A fire has to say what it did, or a hunt failure is undiagnosable (#357).

Without the line a runner logs nothing after startup, however many fires ran and
rows landed. These assert the LINE - that it carries the hunt, the rows and the
duration - and the rows counter beside it.
"""

import time
from types import SimpleNamespace

from scalo.logger import logger

from dfe_engine.hunts.hunt_spec import HuntSpec, HuntStatement
from dfe_engine.hunts.org_fence import rule_settings
from dfe_engine.hunts.rule_compiler import MATCHED
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.settings import DetectionGuardSettings
from tests.support.recording_metrics import Observation

SPEC = HuntSpec(
    hunt_id="brute-force",
    interval_seconds=60,
    queries=["INSERT INTO dfe.detection SELECT * FROM dfe.events WHERE {window}"],
)


class _FakeSummary:
    def __init__(self, written_rows: int) -> None:
        self.written_rows = written_rows


class _FakeCh:
    """A ClickHouse client that reports what its INSERT wrote."""

    def __init__(self, written_rows: int) -> None:
        self._written_rows = written_rows
        self.commands: list[str] = []

    def command(self, sql: str, settings: dict | None = None) -> _FakeSummary:
        self.commands.append(sql)
        return _FakeSummary(self._written_rows)


class _FakeCoordinator:
    def __init__(self) -> None:
        self.runs: list[tuple[str, int, int]] = []

    def get_watermark(self, hunt_id: str) -> int | None:
        return None

    def set_watermark(self, hunt_id: str, watermark: int) -> None:
        pass

    def get_safe_horizon_mark(self, hunt_id: str, mark: str) -> int | None:
        return None

    def set_safe_horizon_mark(self, hunt_id: str, mark: str, value: int) -> None:
        pass

    def record_run(self, hunt_id: str, fire: int, rows_written: int, **_extra: object) -> None:
        self.runs.append((hunt_id, fire, rows_written))


def _run_capturing_logs(worker: HuntWorker) -> list:
    captured: list = []
    handler_id = logger.add(captured.append, level="INFO")
    try:
        worker.run(SPEC, scheduled_start=600)
    finally:
        logger.remove(handler_id)
    return [m for m in captured if "hunt fire complete" in m]


def test_a_completed_fire_logs_one_line_with_the_hunt_rows_and_duration():
    worker = HuntWorker(_FakeCh(written_rows=7), _FakeCoordinator())  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    lines = _run_capturing_logs(worker)

    assert len(lines) == 1
    extra = lines[0].record["extra"]
    assert extra["hunt_id"] == "brute-force"
    assert extra["fire"] == 600
    assert extra["rows_written"] == 7
    assert extra["duration_seconds"] >= 0.0


def test_a_fire_that_found_nothing_still_says_so():
    """Zero rows is a result. Silence is what makes a stopped hunt invisible."""
    worker = HuntWorker(_FakeCh(written_rows=0), _FakeCoordinator())  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    lines = _run_capturing_logs(worker)

    assert len(lines) == 1
    assert lines[0].record["extra"]["rows_written"] == 0


def test_the_rows_a_fire_wrote_reach_the_counter(manager):
    worker = HuntWorker(
        _FakeCh(written_rows=7),
        _FakeCoordinator(),  # ty: ignore[invalid-argument-type]  # a stand-in carrying only the calls this path makes
        metrics=HuntRunnerMetrics(manager),
    )

    worker.run(SPEC, scheduled_start=600)

    assert manager.observed("hunt_rows_written_total") == [
        Observation("hunt_rows_written_total", {"hunt_id": "brute-force"}, "inc", 7)
    ]


def test_a_worker_with_no_metrics_backend_still_runs_the_hunt():
    coord = _FakeCoordinator()
    worker = HuntWorker(_FakeCh(written_rows=3), coord)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    worker.run(SPEC, scheduled_start=600)

    assert coord.runs == [("brute-force", 600, 3)]


class _CountingCh(_FakeCh):
    """A client whose insert fills the cap, and which keeps what each count was sent with."""

    def __init__(self) -> None:
        super().__init__(written_rows=1)
        self.counted: list[dict] = []

    def query(self, sql: str, settings: dict) -> SimpleNamespace:
        self.counted.append(settings)
        return SimpleNamespace(column_names=[MATCHED], result_rows=[(1,)])


def test_a_caps_count_is_read_only_and_held_to_the_hunts_orgs():
    ch = _CountingCh()
    capped = HuntStatement(
        sql="INSERT INTO d.det SELECT * FROM d.src WHERE {window}",
        count_sql="SELECT count() FROM d.src WHERE {window}",
        rule_id="r1",
        source=("d", "src"),
        cap=1,
    )
    spec = SPEC.model_copy(update={"queries": [capped], "tenant_ids": ["acme"]})

    HuntWorker(ch, _FakeCoordinator()).run(spec, scheduled_start=600)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    [sent] = ch.counted
    assert sent.items() >= (rule_settings(["acme"]) | {"readonly": "1"}).items()


class _CostedCh(_FakeCh):
    """A client whose volume preview takes measurable time, and which notes when it started."""

    def __init__(self) -> None:
        super().__init__(written_rows=1)
        self.preview_started: float | None = None

    def query(self, sql: str, settings: dict | None = None) -> SimpleNamespace:
        self.preview_started = time.monotonic()
        time.sleep(0.05)
        return SimpleNamespace(result_rows=[(10, 1)])


class _TimingCoordinator(_FakeCoordinator):
    def __init__(self) -> None:
        super().__init__()
        self.durations_ms: list[float] = []

    def record_run(self, hunt_id: str, fire: int, rows_written: int, **extra: object) -> None:
        super().record_run(hunt_id, fire, rows_written)
        self.durations_ms.append(float(extra["duration_ms"]))  # ty: ignore[invalid-argument-type]  # record_run's duration is a float


def test_a_fire_stores_its_own_duration_without_the_cost_preview():
    ch = _CostedCh()
    coord = _TimingCoordinator()
    spec = HuntSpec(
        hunt_id="brute-force",
        interval_seconds=60,
        tenant_ids=["acme"],
        queries=[
            HuntStatement(
                sql="INSERT INTO dfe.detection SELECT * FROM dfe.events WHERE {window}",
                source=("dfe", "events"),
                where_clause="severity = 1",
            )
        ],
    )
    worker = HuntWorker(ch, coord, guard=DetectionGuardSettings())  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes
    before = time.monotonic()

    worker.run(spec, scheduled_start=600)

    assert ch.preview_started is not None
    assert coord.durations_ms[0] / 1000 <= ch.preview_started - before


def test_a_worker_keeps_only_each_hunts_latest_recorded_fire():
    worker = HuntWorker(_FakeCh(written_rows=1), _FakeCoordinator())  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    for fire in (600, 660, 720):
        worker.run(SPEC, scheduled_start=fire)

    assert [worker.fire_recorded("brute-force", fire) for fire in (600, 660, 720)] == [
        False,
        False,
        True,
    ]
