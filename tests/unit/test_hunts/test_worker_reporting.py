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

import contextlib
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from scalo.logger import logger

from dfe_engine.hunts import rule_batches
from dfe_engine.hunts.ch_coordinator import LeaseLostError
from dfe_engine.hunts.delivery import MatchNotifier
from dfe_engine.hunts.hunt_spec import HuntSpec, HuntStatement
from dfe_engine.hunts.org_fence import rule_settings
from dfe_engine.hunts.rule_batches import HuntFaultError
from dfe_engine.hunts.rule_compiler import MATCHED
from dfe_engine.hunts.runner import HuntFailures
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.settings import DetectionGuardSettings
from tests.support.batch_rules import INTERVAL, batch_rule, batch_spec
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

    def now(self) -> int:
        return 0

    def get_watermark(self, hunt_id: str) -> int | None:
        return None

    def check_lease(self, hunt_id: str) -> None:
        pass

    def set_watermark(self, hunt_id: str, watermark: int) -> None:
        pass

    def get_safe_horizon_mark(self, hunt_id: str, mark: str) -> int | None:
        return None

    def pin_first_fire(self, hunt_id: str, fire: int) -> int:
        return fire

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

    def __init__(self, matched: int = 1) -> None:
        super().__init__(written_rows=1)
        self.counted: list[dict] = []
        self._matched = matched

    def query(self, sql: str, settings: dict) -> SimpleNamespace:
        self.counted.append(settings)
        return SimpleNamespace(column_names=[MATCHED], result_rows=[(self._matched,)])


_CAPPED = HuntStatement(
    sql="INSERT INTO d.det SELECT * FROM d.src WHERE {window}",
    count_sql="SELECT count() FROM d.src WHERE {window}",
    rule_id="r1",
    source=("d", "src"),
    cap=1,
)


def test_a_caps_count_is_read_only_and_held_to_the_hunts_orgs():
    ch = _CountingCh()
    spec = SPEC.model_copy(update={"queries": [_CAPPED], "tenant_ids": ["acme"]})

    HuntWorker(ch, _FakeCoordinator()).run(spec, scheduled_start=600)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    [sent] = ch.counted
    assert sent.items() >= (rule_settings(["acme"]) | {"readonly": "1"}).items()


def test_a_failed_fire_tells_how_many_records_a_rule_at_its_cap_matched():
    class _SecondFails(_CountingCh):
        def command(
            self, sql: str, settings: dict | None = None, **_kwargs: object
        ) -> _FakeSummary:
            if "fails" in sql:
                raise DatabaseError("Code: 999. DB::Exception: no")
            return super().command(sql, settings)

    second = HuntStatement(sql="INSERT INTO d.det SELECT fails WHERE {window}", rule_id="r2")
    spec = SPEC.model_copy(update={"queries": [_CAPPED, second], "tenant_ids": ["acme"]})
    notifier = MatchNotifier(global_channels=["json://example.invalid/x"])
    worker = HuntWorker(_SecondFails(matched=7), _FakeCoordinator(), notifier=notifier)  # ty: ignore[invalid-argument-type]  # stand-ins carrying only the calls this path makes

    with pytest.raises(DatabaseError):
        worker.run(spec, scheduled_start=600)
    alert = worker.failed_alert(spec, None)

    # The one detection its cap let it store and the summary row.
    assert alert is not None
    assert "detected **2** result" in alert.body
    assert "- r1 (7)" in alert.body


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
                tenant_ids=("acme",),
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


def _steps(lost_at: int) -> list[str]:
    """Run a fire that writes at every step, its lease found lost at the *lost_at*th check."""
    steps: list[str] = []

    def query(sql: str, **_kwargs: object) -> SimpleNamespace:
        found = [[1, "acme", 2, 0, 0, 0, [(1, 1, UUID(int=1))]]]
        return SimpleNamespace(result_rows=found if "groupArraySortedIf" in sql else [[0]])

    def command(sql: str, **_kwargs: object) -> _FakeSummary:
        steps.append("insert")
        return _FakeSummary(1)

    def check(_hunt_id: str) -> None:
        steps.append("check")
        if steps.count("check") == lost_at:
            raise LeaseLostError("another runner may have it")

    ch = SimpleNamespace(query=query, command=command)
    coord = SimpleNamespace(
        check_lease=check,
        get_watermark=lambda _hunt_id: 1_000_000,
        get_safe_horizon_mark=lambda _hunt_id, _mark: None,
        record_misses=lambda *_args, **_kwargs: steps.append("record_misses"),
        set_watermark=lambda *_args: steps.append("set_watermark"),
        record_run=lambda *_args, **_kwargs: steps.append("record_run"),
    )
    spec = batch_spec([batch_rule("r0", "dfe")], cap=1)
    spec = spec.model_copy(update={"queries": SPEC.queries})
    with contextlib.suppress(LeaseLostError):
        HuntWorker(ch, coord).run(spec, 1_000_000 + INTERVAL)  # ty: ignore[invalid-argument-type]
    return steps


def test_a_fire_that_loses_its_lease_writes_nothing_more():
    written = ["insert", "insert", "insert", "record_misses", "record_run", "set_watermark"]
    whole = [step for write in written for step in ("check", write)]

    # The rule's detections, its summary at the cap, and the direct query.
    assert _steps(0) == whole
    for lost_at in range(1, len(written) + 1):
        assert _steps(lost_at) == whole[: 2 * lost_at - 1]


def _events(count: int) -> list[tuple[int, int, UUID]]:
    return [(1, 1, UUID(int=n + 1)) for n in range(count)]


def _alerting_worker(found: list, command: Callable[..., object], **coord: object) -> HuntWorker:
    """A worker with a destination, whose one batched read finds *found*."""

    def query(sql: str, **_kwargs: object) -> SimpleNamespace:
        now = [[7 if "now64" in sql else 0]]
        return SimpleNamespace(result_rows=[found] if "groupArraySortedIf" in sql else now)

    return HuntWorker(
        SimpleNamespace(query=query, command=command),
        SimpleNamespace(  # ty: ignore[invalid-argument-type]
            now=lambda: 0,
            check_lease=lambda _hunt_id: None,
            get_watermark=lambda _hunt_id: 1_000_000,
            get_safe_horizon_mark=lambda _hunt_id, _mark: None,
            **coord,
        ),
        notifier=MatchNotifier(global_channels=["json://example.invalid/x"]),
    )


@pytest.mark.parametrize(
    ("matches", "stored", "first", "lands", "want", "want_marks"),
    [
        pytest.param(1, 0, 1, 9, "detected **1** result", [7, 0], id="stored_by_this_try"),
        pytest.param(0, 1, 0, 9, None, [], id="stored_by_an_earlier_try"),
        pytest.param(5, 3, 0, 9, None, [], id="over_a_cap_an_earlier_try_filled"),
        # What the last write stored isn't known, so the mark stays.
        pytest.param(3, 0, 3, 2, "detected **2** result", [7], id="a_later_chunk_not_stored"),
    ],
)
def test_a_failed_fire_of_shared_rules_alerts_only_what_this_try_stored(
    monkeypatch, matches, stored, first, lands, want, want_marks
):
    monkeypatch.setattr(rule_batches, "CHUNK_DETECTIONS", 1)
    results = iter([1] * lands)
    marks: list[int] = []

    def unrecorded(*_args: object, **_kwargs: object) -> None:
        raise DatabaseError("Code: 999. DB::Exception: no")

    worker = _alerting_worker(
        [1, "acme", matches, 0, 0, stored, _events(first)],
        lambda _sql, **_kwargs: _FakeSummary(next(results, 0)),
        record_misses=unrecorded,
        set_safe_horizon_mark=lambda _hunt_id, _mark, value: marks.append(value),
    )
    spec = batch_spec([batch_rule("r0", "dfe")])

    with pytest.raises((DatabaseError, HuntFaultError)):
        worker.run(spec, 1_000_000 + INTERVAL)
    alert = worker.failed_alert(spec, None)

    assert (alert is None) if want is None else (alert is not None and want in alert.body)
    worker.alert_kept(spec.hunt_id)
    assert marks == want_marks
    assert worker.failed_alert(spec, None) is None


@pytest.mark.parametrize(
    ("code", "rows"),
    [
        # The detection that landed, and the row that says the rest were refused.
        pytest.param(47, 2, id="refused"),
        pytest.param(159, 3, id="stored_by_a_second_try"),
    ],
)
def test_a_rule_whose_write_fails_part_way_is_told_by_each_match_once(monkeypatch, code, rows):
    monkeypatch.setattr(rule_batches, "CHUNK_DETECTIONS", 1)
    writes = iter([None, DatabaseError(f"Code: {code}. DB::Exception: no")])
    alerts: list[Any] = []

    def command(_sql: str, **_kwargs: object) -> _FakeSummary:
        if fault := next(writes, None):
            raise fault
        return _FakeSummary(1)

    worker = _alerting_worker(
        [1, "acme", 3, 0, 0, 0, _events(3)],
        command,
        record_misses=lambda *_args, **_kwargs: None,
        set_safe_horizon_mark=lambda *_args: None,
        waiting_alert=lambda *_args: (None, 0),
        record_run=lambda *_args, alert, **_kwargs: alerts.append(alert),
        set_watermark=lambda *_args: None,
        record_alert=lambda *_args: True,
    )

    worker.run(batch_spec([batch_rule("r0", "dfe")]), 1_000_000 + INTERVAL)

    [alert] = alerts
    assert f"detected **{rows}** result" in alert.body
    assert "Rule r0 (3)" in alert.body


class _Recording:
    """A client and coordinator that keep each statement's settings and each miss.

    Statements holding *fails* fail with *code*, and every read finds one match.
    """

    def __init__(self, fails: str = "no statement", code: int = 47) -> None:
        self.fails, self.code = fails, code
        self.sent: list[tuple[str, dict]] = []
        self.missed: dict[str, str] = {}
        self.partly: set[str] = set()
        self.watermark = 1_000_000

    def _send(self, sql: str, settings: dict | None) -> None:
        self.sent.append((sql, settings or {}))
        if self.fails in sql:
            raise DatabaseError(f"Code: {self.code}. DB::Exception: no")

    def query(self, sql: str, settings: dict | None = None, **_kwargs: object) -> SimpleNamespace:
        self._send(sql, settings)
        found = [[1, "acme", 2, 0, 0, 0, [(1, 1, UUID(int=1))]]]
        rows = found if "groupArraySortedIf" in sql else [[0, 0]]
        return SimpleNamespace(result_rows=rows, column_names=["matched"])

    def command(self, sql: str, settings: dict | None = None, **_kwargs: object) -> _FakeSummary:
        self._send(sql, settings)
        return _FakeSummary(1)

    def run(self, spec: HuntSpec, **options: Any) -> None:
        coord = SimpleNamespace(
            check_lease=lambda _hunt_id: None,
            get_watermark=lambda _hunt_id: self.watermark,
            get_safe_horizon_mark=lambda _hunt_id, _mark: None,
            record_misses=self._record,
            set_watermark=lambda _hunt_id, end: setattr(self, "watermark", end),
            record_run=lambda *_args, **_kwargs: None,
        )
        HuntWorker(self, coord, **options).run(spec, 1_000_000 + INTERVAL)  # ty: ignore[invalid-argument-type]

    def _record(self, _hunt: str, _fire: int, missed: dict, _window: tuple, *, partly: set) -> None:
        # What the next fire can't know is written before the watermark moves.
        assert self.watermark == 1_000_000
        self.missed, self.partly = dict(missed), set(partly)


def test_every_statement_of_a_batch_takes_the_memory_setting(manager):
    seen = _Recording()

    seen.run(
        batch_spec([batch_rule("r0", "dfe")], cap=1),
        max_memory=5,
        metrics=HuntRunnerMetrics(manager),
    )

    reads = [settings for sql, settings in seen.sent if "`dfe`" in sql]
    # The overlap count, the read, the detections and the row for those left out.
    assert len(reads) == 4
    assert {settings.get("max_memory_usage") for settings in reads} == {"5"}


def test_a_rule_left_out_is_a_miss_before_the_watermark_moves():
    seen = _Recording()

    seen.run(SPEC.model_copy(update={"skipped_rules": {"bad": "names _org_id"}}))

    assert (seen.missed, seen.partly) == ({"bad": "names _org_id"}, set())


_EDITED = HuntStatement(sql="INSERT INTO t SELECT edited WHERE {window}", rule_id="edited")


@pytest.mark.parametrize(
    ("batched", "code", "held"),
    [
        pytest.param(True, 47, False, id="its-own-fault"),
        pytest.param(True, 202, True, id="the-servers"),
        pytest.param(False, 47, True, id="no-other-rule"),
    ],
)
def test_a_rule_run_by_itself_beside_a_batch_stops_no_other(batched, code, held):
    seen = _Recording("SELECT edited", code)
    spec = batch_spec([batch_rule("r0", "dfe")]) if batched else SPEC
    spec = spec.model_copy(update={"queries": [_EDITED]})

    with pytest.raises((HuntFaultError, DatabaseError)) if held else contextlib.nullcontext():
        seen.run(spec)

    assert (seen.watermark == 1_000_000) is held
    assert set(seen.missed) == (set() if held else {"edited"})


@pytest.mark.parametrize(("failing", "missed"), [(1, set()), (2, {"edited"})])
def test_a_rule_run_by_itself_has_a_second_try_and_then_rests(failing, missed):
    seen, failures = _Recording("SELECT edited", 159), HuntFailures()
    spec = batch_spec([batch_rule("r0", "dfe")]).model_copy(
        update={"queries": [_EDITED], "missed_rules": {"edited": "an org has no tenant ids"}}
    )
    send = seen._send

    def fail_for_a_while(sql, settings):
        tries = sum(seen.fails in text for text, _settings in seen.sent)
        seen.code = 159 if tries < failing else 0
        if seen.fails in sql and not seen.code:
            seen.sent.append((sql, settings or {}))
            return
        send(sql, settings)

    seen._send = fail_for_a_while
    for _started in range(2):
        seen.watermark = 1_000_000
        seen.run(spec, failures=failures)
        assert {r for r in seen.missed if r not in seen.partly} == missed

    tries = sum(seen.fails in sql for sql, _settings in seen.sent)
    assert tries == (2 if missed else 3)


def test_matches_past_the_cap_that_cant_be_counted_are_named():
    seen = _Recording("count_all", 159)
    capped = _EDITED.model_copy(
        update={"cap": 1, "count_sql": "SELECT count_all WHERE {window}", "target": ("dfe", "d")}
    )

    seen.run(SPEC.model_copy(update={"queries": [capped]}))

    assert seen.partly == {"edited"}
    assert "it stored 1 matches, its cap" in seen.missed["edited"]


_SOLO = HuntStatement(
    sql="INSERT INTO d.det SELECT * FROM d.src WHERE {window} AND {unseen}",
    rule_id="solo",
    source=("d", "src"),
    target=("d", "det"),
    tenant_ids=("acme",),
)


@pytest.mark.parametrize(
    ("beside_a_batch", "mark", "answered", "counts", "since"),
    [
        pytest.param(False, 0, 0, 3, 2_000_000_000, id="alone"),
        pytest.param(True, 0, 0, 3, 2_000_000_000, id="beside_a_batch"),
        pytest.param(True, 1, 0, 3, 1_000_000_000, id="marked_before_its_window"),
        pytest.param(True, 0, 3, 0, 2_000_000_000, id="counted_on_a_replica_that_lags"),
    ],
)
def test_a_solo_write_with_no_answer_is_alerted_by_what_the_table_took(
    beside_a_batch, mark, answered, counts, since
):
    """The first write's answer is lost, and the second says it stored *answered* rows."""
    marks: dict[str, int] = {"untold": mark}
    counted: list[str] = []
    runs: list = []
    lost = [DatabaseError("Code: 159. TIMEOUT_EXCEEDED: Timeout exceeded")]

    def query(sql: str, **_kwargs: object) -> SimpleNamespace:
        if "groupArraySortedIf" in sql:
            return SimpleNamespace(result_rows=[])
        if sql.startswith("SELECT rule_id, count()"):
            counted.append(sql)
            held = "`det`" in sql and counts
            return SimpleNamespace(result_rows=[["solo", counts, counts]] if held else [])
        return SimpleNamespace(result_rows=[[2_000_000_000 if "now64" in sql else 0]])

    def command(_sql: str, **_kwargs: object) -> _FakeSummary:
        if lost:
            raise lost.pop()
        return _FakeSummary(answered)

    worker = HuntWorker(
        SimpleNamespace(query=query, command=command),
        SimpleNamespace(  # ty: ignore[invalid-argument-type]
            now=lambda: 0,
            check_lease=lambda _hunt_id: None,
            get_watermark=lambda _hunt_id: 1_000_000,
            set_watermark=lambda *_args: None,
            get_safe_horizon_mark=lambda _hunt_id, mark: marks.get(mark) or None,
            set_safe_horizon_mark=lambda _hunt_id, mark, value: marks.update({mark: value}),
            record_misses=lambda *_args, **_kwargs: None,
            record_run=lambda *_args, alert=None, **_kwargs: runs.append(alert),
            waiting_alert=lambda _hunt_id, _fire: (None, 0),
            record_alert=lambda *_args: True,
        ),
        notifier=MatchNotifier(global_channels=["json://127.0.0.1:9/x"]),
    )
    spec = batch_spec([batch_rule("r0", "dfe")] if beside_a_batch else [])
    spec = spec.model_copy(
        update={"queries": [_SOLO], "customers": ["acme"], "tenant_ids": ["acme"]}
    )

    if not beside_a_batch:
        with pytest.raises(DatabaseError):
            worker.run(spec, 1_000_000 + INTERVAL)
        assert worker.failed_alert(spec, None) is None
        assert marks["untold"] == since
    worker.run(spec, 1_000_000 + INTERVAL)

    [alert] = runs
    assert alert is not None
    assert "detected **3** result" in alert.body
    assert "- solo (3)" in alert.body
    assert f"fromUnixTimestamp64Milli({since})" in counted[0]
    assert marks["untold"] == 0
