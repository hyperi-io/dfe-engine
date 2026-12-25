#  Project:      dfe-engine
#  File:         tests/unit/test_clickhouse/test_console_reads.py
#  Purpose:      What a read a console request waits on does with a failing ClickHouse
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A short budget for a server that cannot be reached, and no other change."""

import contextlib
import socket
import threading
import time
from types import SimpleNamespace

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError
from scalo.resilience import ServiceUnavailable

from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager, console_read
from dfe_engine.settings import ClickHouseResilienceSettings, DFESettings

_BUDGET = 2.0
_RATE_LIMITED = "Code: 202. DB::Exception: Too many simultaneous queries"


class _Clock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def now(self) -> float:
        return self.seconds

    def sleep(self, seconds: float) -> None:
        self.seconds += seconds


def _settings() -> DFESettings:
    settings = DFESettings(env="test")
    settings.clickhouse.resilience = ClickHouseResilienceSettings(budget_seconds=60.0)
    return settings


def _manager(clock: _Clock, **kwargs) -> ClickHouseManager:
    return ClickHouseManager(settings=_settings(), sleep=clock.sleep, now=clock.now, **kwargs)


@pytest.mark.parametrize(
    ("error", "clears_at", "answers"),
    [
        (DatabaseError(_RATE_LIMITED), 20.0, True),
        (OperationalError("connection refused"), 20.0, False),
        (OperationalError("connection refused"), 1.0, True),
    ],
    ids=["rate-limit-keeps-the-long-backoff", "outage-outlasts", "outage-clears"],
)
def test_only_an_unreachable_server_gets_the_short_budget(
    error: Exception, clears_at: float, answers: bool
) -> None:
    clock = _Clock()
    manager = _manager(clock)

    def op() -> str:
        if clock.seconds < clears_at:
            raise error
        return "rows"

    with console_read(_BUDGET):
        if answers:
            assert manager.run_resilient(op) == "rows"
        else:
            with pytest.raises(ServiceUnavailable):
                manager.run_resilient(op)
            assert clock.seconds <= _BUDGET


def test_one_request_spends_the_budget_once() -> None:
    clock = _Clock()
    manager = _manager(clock)

    def op() -> None:
        raise OperationalError("connection refused")

    with console_read(_BUDGET):
        for _read in range(3):
            with pytest.raises(ServiceUnavailable):
                manager.run_resilient(op)

    assert clock.seconds <= _BUDGET


def test_a_read_starts_the_cloud_wake_and_does_not_wait_for_it() -> None:
    started, release = threading.Event(), threading.Event()
    wakes: list[int] = []

    class _Service:
        def status(self):
            return SimpleNamespace(is_running=False, state="stopped")

        def start(self) -> None:
            wakes.append(1)
            started.set()
            release.wait(30.0)

    clock = _Clock()
    settings = _settings()
    settings.clickhouse.cloud.autowake = True
    manager = ClickHouseManager(
        settings=settings, sleep=clock.sleep, now=clock.now, cloud_service=_Service()
    )

    def op() -> None:
        raise OperationalError("connection refused")

    try:
        for _request in range(3):
            with console_read(_BUDGET), pytest.raises(ServiceUnavailable):
                manager.run_resilient(op)
        assert started.wait(10.0)
        # One wake is in flight at a time, however many reads meet the outage.
        assert len(wakes) == 1
    finally:
        release.set()


def test_a_busy_server_is_asked_once_with_resilience_off() -> None:
    clock = _Clock()
    settings = _settings()
    settings.clickhouse.resilience = ClickHouseResilienceSettings(enabled=False)
    manager = ClickHouseManager(settings=settings, sleep=clock.sleep, now=clock.now)
    calls: list[int] = []

    def op() -> None:
        calls.append(1)
        raise DatabaseError(_RATE_LIMITED)

    with console_read(_BUDGET), pytest.raises(DatabaseError):
        manager.run_resilient(op)

    assert len(calls) == 1


@pytest.fixture
def silent_server():
    """A port that takes connections and never says anything."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        yield server.getsockname()[1]


@pytest.mark.parametrize("readers", [1, 8], ids=["alone", "together"])
def test_a_read_gives_up_on_a_server_that_never_answers_the_handshake(
    silent_server: int, readers: int
) -> None:
    manager = ClickHouseManager(
        {"ch_host": "127.0.0.1", "ch_port": silent_server, "ch_secure": True},
        settings=_settings(),
    )
    took: list[float] = []

    def read() -> None:
        started = time.monotonic()
        with console_read(_BUDGET), contextlib.suppress(ServiceUnavailable):
            manager.get_clickhouse_client().query("SELECT 1")
        took.append(time.monotonic() - started)

    threads = [threading.Thread(target=read, daemon=True) for _ in range(readers)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60.0)
    finally:
        manager.close()

    assert len(took) == readers
    assert max(took) < _BUDGET + 1.5
