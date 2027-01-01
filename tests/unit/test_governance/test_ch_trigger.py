#  Project:      dfe-engine
#  File:         tests/unit/test_governance/test_ch_trigger.py
#  Purpose:      The background CH RBAC reconcile runs once per burst, one at a time
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The trigger an org or group change fires, driven with a real call recorder.

The reconcile stands in as a recorder of its own calls, so each test counts what
ran, and a real prometheus manager counts how each run ended.
"""

import asyncio
import itertools
import threading
import time
from types import SimpleNamespace

import clickhouse_connect
import pytest
from prometheus_client.parser import text_string_to_metric_families
from scalo.logger import logger
from scalo.metrics import create_metrics

from dfe_engine.governance.ch import (
    ProjectionSkips,
    ReconcileMetrics,
    ReconcileResult,
    ReconcileTrigger,
    note_ch_projection,
    note_ch_rbac_reconciled,
)
from dfe_engine.governance.ch.trigger import (
    PROJECTION_SKIPS,
    RECONCILES,
    RETRIES,
    request_every,
)

# The gauge an operator alerts on, by the name the scrape carries.
UNCONVERGED = "ch_rbac_reconcile_unconverged"

_SETTLE = 0.2
_WAIT = 10.0


class _Recorder:
    """A reconcile that records each call. It can hold a call open or fail it."""

    def __init__(self, *, errors: list[str] | None = None) -> None:
        self.calls = 0
        self.running = 0
        self.most_at_once = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.raise_next: Exception | None = None
        self._errors = errors or []
        self._lock = threading.Lock()

    def __call__(self) -> ReconcileResult:
        with self._lock:
            self.calls += 1
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        self.started.set()
        try:
            self.release.wait(_WAIT)
            if self.raise_next is not None:
                exc, self.raise_next = self.raise_next, None
                raise exc
            return ReconcileResult(errors=list(self._errors))
        finally:
            with self._lock:
                self.running -= 1


def _outcomes(manager, reconcile: str = "rbac") -> dict[str, float]:
    counts: dict[str, float] = {}
    for family in text_string_to_metric_families(manager.metrics_text):
        for sample in family.samples:
            if sample.name == RECONCILES and sample.labels["reconcile"] == reconcile:
                counts[sample.labels["outcome"]] = sample.value
    return counts


def _manager():
    return create_metrics("test", backend="prometheus", enable_auto_update=False)


def test_a_burst_of_changes_is_one_reconcile() -> None:
    recorder = _Recorder()
    trigger = ReconcileTrigger(recorder, settle_seconds=_SETTLE)

    for _ in range(10):
        trigger.request()
    assert trigger.wait_idle(_WAIT)
    assert recorder.calls == 1

    trigger.request()
    assert trigger.wait_idle(_WAIT)
    assert recorder.calls == 2


def test_request_returns_before_the_reconcile_runs() -> None:
    """The write that asked must not wait for ClickHouse."""
    recorder = _Recorder()
    recorder.release.clear()
    trigger = ReconcileTrigger(recorder, settle_seconds=0.0)

    started = time.monotonic()
    trigger.request()
    assert recorder.started.wait(_WAIT)
    trigger.request()
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    recorder.release.set()
    assert trigger.wait_idle(_WAIT)


def test_a_change_during_a_run_gets_exactly_one_more_run() -> None:
    """The run in flight may have read the stores before the change, so one more follows."""
    recorder = _Recorder()
    recorder.release.clear()
    trigger = ReconcileTrigger(recorder, settle_seconds=_SETTLE)

    trigger.request()
    assert recorder.started.wait(_WAIT)
    for _ in range(5):
        trigger.request()
    recorder.release.set()

    assert trigger.wait_idle(_WAIT)
    assert recorder.calls == 2
    assert recorder.most_at_once == 1


def _wait_for(check, timeout: float = _WAIT) -> bool:
    """Poll ``check`` until it holds or ``timeout`` passes. Returns whether it held."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return check()


def test_a_failed_reconcile_is_counted_and_run_again_without_another_change() -> None:
    """An org created while ClickHouse is down is provisioned once it is back."""
    manager = _manager()
    recorder = _Recorder()
    trigger = ReconcileTrigger(
        recorder,
        metrics=ReconcileMetrics(manager),
        settle_seconds=_SETTLE,
        retry_initial_seconds=0.1,
    )
    recorder.raise_next = ConnectionRefusedError("clickhouse is down")

    trigger.request()

    assert trigger.wait_idle(_WAIT)
    assert recorder.calls == 2
    assert _outcomes(manager) == {"failed": 1.0, "ok": 1.0}


def test_retries_back_off_and_stop_growing_at_the_cap() -> None:
    calls: list[float] = []

    def down() -> ReconcileResult:
        calls.append(time.monotonic())
        raise ConnectionRefusedError("clickhouse is down")

    trigger = ReconcileTrigger(
        down, settle_seconds=0.0, retry_initial_seconds=0.1, retry_max_seconds=0.4
    )

    trigger.request()
    assert _wait_for(lambda: len(calls) >= 6)
    assert trigger.close(_WAIT)

    # Nominal 0.1, 0.2, then 0.4 each, each jittered into its upper half. Uncapped
    # the fifth gap would be 1.6.
    gaps = [later - earlier for earlier, later in itertools.pairwise(calls)]
    assert gaps[0] >= 0.05
    assert gaps[1] >= 0.1
    assert all(gap >= 0.2 for gap in gaps[2:5])
    assert max(gaps[2:5]) < 0.8


def test_each_retry_wait_is_jittered_within_the_upper_half_of_its_back_off() -> None:
    trigger = ReconcileTrigger(ReconcileResult, retry_initial_seconds=4.0, retry_max_seconds=300.0)

    waits = {failures: [trigger._backoff(failures) for _ in range(200)] for failures in (1, 3, 9)}

    assert all(2.0 <= w <= 4.0 for w in waits[1])
    assert all(8.0 <= w <= 16.0 for w in waits[3])
    assert all(150.0 <= w <= 300.0 for w in waits[9])
    assert len({round(w, 6) for w in waits[9]}) > 1, "the waits at the cap are all one value"


def _retries(manager) -> dict[str, float]:
    counts: dict[str, float] = {}
    for family in text_string_to_metric_families(manager.metrics_text):
        for sample in family.samples:
            if sample.name == RETRIES:
                counts[sample.labels["reconcile"]] = sample.value
    return counts


def test_a_startup_run_that_gets_through_starts_no_background_run() -> None:
    manager = _manager()
    recorder = _Recorder()
    trigger = ReconcileTrigger(recorder, metrics=ReconcileMetrics(manager))

    assert trigger.run_now() is True

    assert trigger.wait_idle(0.0)
    assert recorder.calls == 1
    assert _outcomes(manager) == {"ok": 1.0}
    assert _retries(manager) == {}


def test_a_startup_run_that_fails_is_retried_until_it_gets_through() -> None:
    """ClickHouse down at the engine's boot: the users arrive once it is back, no restart."""
    manager = _manager()
    recorder = _Recorder()
    failures = iter([ConnectionRefusedError("clickhouse is down")] * 3)

    def down_three_times() -> ReconcileResult:
        recorder.raise_next = next(failures, None)
        return recorder()

    trigger = ReconcileTrigger(
        down_three_times,
        metrics=ReconcileMetrics(manager),
        reconcile="service_roles",
        retry_initial_seconds=0.05,
    )

    assert trigger.run_now() is False
    assert trigger.wait_idle(_WAIT)

    assert recorder.calls == 4
    assert _outcomes(manager, "service_roles") == {"failed": 3.0, "ok": 1.0}
    assert _retries(manager) == {"service_roles": 3.0}


def test_a_reconcile_that_got_through_elsewhere_stands_a_retry_down() -> None:
    """The governance endpoint's run covers the identities the retry was waiting to make."""
    recorder = _Recorder()
    recorder.raise_next = ConnectionRefusedError("clickhouse is down")
    trigger = ReconcileTrigger(recorder, settle_seconds=0.0, retry_initial_seconds=_WAIT * 6)

    assert trigger.run_now() is False
    started = time.monotonic()
    trigger.succeeded()

    assert trigger.wait_idle(_WAIT / 2)
    assert time.monotonic() - started < _WAIT / 2
    assert recorder.calls == 1


def test_a_change_waiting_behind_a_retry_still_runs_after_one_got_through_elsewhere() -> None:
    recorder = _Recorder()
    recorder.raise_next = ConnectionRefusedError("clickhouse is down")
    trigger = ReconcileTrigger(recorder, settle_seconds=0.0, retry_initial_seconds=0.3)

    assert trigger.run_now() is False
    trigger.request()
    trigger.succeeded()

    assert trigger.wait_idle(_WAIT)
    assert recorder.calls == 2


def test_note_reconciled_stands_down_whichever_trigger_the_app_carries() -> None:
    recorder = _Recorder()
    recorder.raise_next = ConnectionRefusedError("clickhouse is down")
    trigger = ReconcileTrigger(recorder, reconcile="service_roles", retry_initial_seconds=_WAIT * 6)
    state = SimpleNamespace(ch_service_role_reconcile=trigger)

    assert trigger.run_now() is False
    note_ch_rbac_reconciled(state)

    assert trigger.wait_idle(_WAIT / 2)
    assert recorder.calls == 1


def _unconverged(manager) -> dict[str, float]:
    found: dict[str, float] = {}
    for family in text_string_to_metric_families(manager.metrics_text):
        for sample in family.samples:
            if sample.name == UNCONVERGED:
                found[sample.labels["reconcile"]] = sample.value
    return found


class _PartialThenClean:
    """A reconcile whose first ``partial_runs`` runs leave a statement failed."""

    def __init__(self, partial_runs: int) -> None:
        self.calls = 0
        self._partial_runs = partial_runs

    def __call__(self) -> ReconcileResult:
        self.calls += 1
        if self.calls <= self._partial_runs:
            return ReconcileResult(errors=["GRANT INSERT ON dfe.otel_* failed"])
        return ReconcileResult()


def test_a_reconcile_with_failed_statements_is_counted_partial_and_retried() -> None:
    """A GRANT the server refused leaves an app unable to connect, so it is run again."""
    manager = _manager()
    reconcile = _PartialThenClean(partial_runs=2)
    trigger = ReconcileTrigger(
        reconcile,
        metrics=ReconcileMetrics(manager),
        settle_seconds=_SETTLE,
        retry_initial_seconds=0.05,
    )

    trigger.request()
    assert trigger.wait_idle(_WAIT)
    assert reconcile.calls == 3
    assert _outcomes(manager) == {"partial": 2.0, "ok": 1.0}
    assert _retries(manager) == {"rbac": 2.0}


def test_a_startup_run_with_failed_statements_did_not_get_through() -> None:
    manager = _manager()
    reconcile = _PartialThenClean(partial_runs=1)
    trigger = ReconcileTrigger(
        reconcile,
        metrics=ReconcileMetrics(manager),
        reconcile="service_roles",
        retry_initial_seconds=0.05,
    )

    assert trigger.run_now() is False
    assert trigger.wait_idle(_WAIT)
    assert reconcile.calls == 2
    assert _retries(manager) == {"service_roles": 1.0}


def test_the_unconverged_gauge_holds_while_statements_keep_failing() -> None:
    """The engine stays Ready, so the gauge is where a refused GRANT shows."""
    manager = _manager()
    trigger = ReconcileTrigger(
        _PartialThenClean(partial_runs=10**6),
        metrics=ReconcileMetrics(manager),
        reconcile="service_roles",
        retry_initial_seconds=_WAIT * 6,
    )

    assert trigger.run_now() is False
    assert _unconverged(manager) == {"service_roles": 1.0}
    assert trigger.close(_WAIT)


def test_the_unconverged_gauge_clears_once_a_run_applies_everything() -> None:
    manager = _manager()
    trigger = ReconcileTrigger(
        _PartialThenClean(partial_runs=1),
        metrics=ReconcileMetrics(manager),
        retry_initial_seconds=0.05,
    )

    assert trigger.run_now() is False
    assert trigger.wait_idle(_WAIT)
    assert _unconverged(manager) == {"rbac": 0.0}


def test_a_raised_reconcile_reads_as_unconverged_too() -> None:
    manager = _manager()
    recorder = _Recorder()
    recorder.raise_next = ConnectionRefusedError("clickhouse is down")
    trigger = ReconcileTrigger(
        recorder, metrics=ReconcileMetrics(manager), retry_initial_seconds=_WAIT * 6
    )

    assert trigger.run_now() is False
    assert _unconverged(manager) == {"rbac": 1.0}
    assert trigger.close(_WAIT)


def test_a_reconcile_against_an_unreachable_clickhouse_is_counted_failed() -> None:
    """The failure a real deployment sees: the admin client cannot connect."""
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    def reconcile() -> ReconcileResult:
        client = clickhouse_connect.get_client(
            host="127.0.0.1", port=port, connect_timeout=1, send_receive_timeout=1
        )
        client.command("SELECT 1")
        return ReconcileResult()

    manager = _manager()
    trigger = ReconcileTrigger(
        reconcile,
        metrics=ReconcileMetrics(manager),
        settle_seconds=0.0,
        retry_initial_seconds=_WAIT * 6,
    )

    trigger.request()
    assert _wait_for(lambda: _outcomes(manager) == {"failed": 1.0})
    assert trigger.close(_WAIT)
    assert _outcomes(manager) == {"failed": 1.0}


def test_close_ends_the_wait_before_a_retry() -> None:
    recorder = _Recorder()
    recorder.raise_next = ConnectionRefusedError("clickhouse is down")
    trigger = ReconcileTrigger(recorder, settle_seconds=0.0, retry_initial_seconds=_WAIT * 6)

    trigger.request()
    assert _wait_for(lambda: recorder.calls == 1 and recorder.running == 0)
    started = time.monotonic()

    assert trigger.close(_WAIT)
    assert time.monotonic() - started < _WAIT / 2
    assert recorder.calls == 1


def test_close_drops_a_settling_run_and_refuses_new_ones() -> None:
    recorder = _Recorder()
    trigger = ReconcileTrigger(recorder, settle_seconds=_WAIT)

    trigger.request()
    started = time.monotonic()
    assert trigger.close(_WAIT)
    assert time.monotonic() - started < _WAIT / 2

    trigger.request()
    assert trigger.wait_idle(_WAIT)
    assert recorder.calls == 0


def test_close_waits_for_the_run_in_flight() -> None:
    recorder = _Recorder()
    recorder.release.clear()
    trigger = ReconcileTrigger(recorder, settle_seconds=0.0)

    trigger.request()
    assert recorder.started.wait(_WAIT)
    assert trigger.close(0.1) is False
    recorder.release.set()
    assert trigger.close(_WAIT) is True
    assert recorder.calls == 1


_SKIPPED = ReconcileResult(projection_missing=["dfe_meta.ch_tiers", "dfe_meta.orgs"])
_SKIP_LINE = "CH RBAC projection left unwritten"


def _projection_skips(manager) -> float:
    for family in text_string_to_metric_families(manager.metrics_text):
        for sample in family.samples:
            if sample.name == PROJECTION_SKIPS:
                return sample.value
    return 0.0


def _warnings_naming(lines: list[str], text: str) -> int:
    return sum(1 for line in lines if line.startswith("WARNING") and text in line)


def test_every_projection_skip_is_counted_and_only_the_first_of_a_run_is_logged() -> None:
    """A deployment with the schema phase off skips on every reconcile, so the line goes out once."""
    manager = _manager()
    skips = ProjectionSkips(manager)
    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG", format="{level} {message} {extra}")
    try:
        for _ in range(3):
            skips.note(_SKIPPED)
    finally:
        logger.remove(sink)

    assert _projection_skips(manager) == 3.0
    assert _warnings_naming(lines, _SKIP_LINE) == 1
    assert any("dfe_meta.orgs" in line for line in lines)


def test_a_projection_written_in_between_lets_the_next_skip_log_again() -> None:
    manager = _manager()
    skips = ProjectionSkips(manager)
    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG", format="{level} {message} {extra}")
    try:
        skips.note(_SKIPPED)
        skips.note(ReconcileResult())
        skips.note(_SKIPPED)
    finally:
        logger.remove(sink)

    assert _projection_skips(manager) == 2.0
    assert _warnings_naming(lines, _SKIP_LINE) == 2


def test_a_written_projection_counts_nothing() -> None:
    manager = _manager()
    ProjectionSkips(manager).note(ReconcileResult())

    assert _projection_skips(manager) == 0.0


def test_note_ch_projection_reaches_the_apps_counter_and_tolerates_an_app_without_one() -> None:
    manager = _manager()
    state = SimpleNamespace(ch_projection_skips=ProjectionSkips(manager))

    note_ch_projection(state, _SKIPPED)
    note_ch_projection(SimpleNamespace(), _SKIPPED)

    assert _projection_skips(manager) == 1.0


def test_a_run_that_has_failed_for_weeks_still_waits_the_maximum() -> None:
    """An uncapped power overflows a float, which would end the worker for good."""
    trigger = ReconcileTrigger(ReconcileResult, retry_initial_seconds=5.0, retry_max_seconds=300.0)

    assert 150.0 <= trigger._backoff(100_000) <= 300.0


@pytest.mark.parametrize("asked_by", ["a change", "a startup run"])
def test_a_new_change_does_not_wait_out_the_back_off(asked_by) -> None:
    recorder = _Recorder()
    recorder.raise_next = ConnectionRefusedError("clickhouse is down")
    trigger = ReconcileTrigger(recorder, settle_seconds=0.0, retry_initial_seconds=_WAIT * 6)
    if asked_by == "a change":
        trigger.request()
        assert _wait_for(lambda: recorder.calls == 1 and recorder.running == 0)
    else:
        assert trigger.run_now() is False

    trigger.request()

    assert trigger.wait_idle(_WAIT / 2)
    assert recorder.calls == 2


@pytest.mark.parametrize(("now", "waited"), [(True, 0.0), (False, 0.3)])
def test_a_timed_pass_runs_again_with_no_change_asking_for_it(now: bool, waited: float) -> None:
    reconcile = _Recorder()
    trigger = ReconcileTrigger(reconcile, settle_seconds=0.0)
    began = time.monotonic()
    first: list[float] = []

    async def watch() -> None:
        ticker = asyncio.create_task(request_every(trigger, 0.3, now=now))
        async with asyncio.timeout(_WAIT):
            while reconcile.calls < 2:
                if reconcile.calls and not first:
                    first.append(time.monotonic() - began)
                await asyncio.sleep(0.01)
        ticker.cancel()

    asyncio.run(watch())
    trigger.close(_WAIT)
    assert first[0] >= waited
