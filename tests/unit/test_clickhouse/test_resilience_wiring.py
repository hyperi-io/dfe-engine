#  Project:      dfe-engine
#  File:         tests/unit/test_clickhouse/test_resilience_wiring.py
#  Purpose:      CH manager <-> scalo ReconnectingResilience wiring
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The CH manager's binding of scalo's ReconnectingResilience.

Exercises the WIRING (not scalo's engine, which scalo tests): the manager builds
a :class:`~scalo.resilience.ReconnectingResilience` with the CH classifiers, the
reconnect, and the CH Cloud auto-wake hook, sourced from the ``clickhouse``
settings. Faults are injected as REAL exceptions (driver-style ``Code: NNN``
strings and Python ``ConnectionError``) - no ClickHouse and no mocks of internal
code. The clock is faked so the back-off never really sleeps or races a wall
clock. The ONLY double is the external CH Cloud lifecycle (a billable network
call), the sanctioned external-paid-service exception - it records ``start()``
and never touches the network.
"""

from __future__ import annotations

import contextlib
import logging
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from scalo.logger import logger
from scalo.resilience import OutageState, ServiceUnavailable

from dfe_engine.clickhouse import clickhouse_manager
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.clickhouse.cloud import CloudServiceStatus
from dfe_engine.clickhouse.tls import resolve_clickhouse_tls
from dfe_engine.settings import ClickHouseResilienceSettings, DFESettings

if TYPE_CHECKING:
    from clickhouse_connect.driver import Client


class _Clock:
    """Injectable clock - sleep advances a monotonic counter, never a real clock."""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class _FlakyOp:
    """A REAL op that raises a scripted error sequence, then returns a value.

    Not a mock - a plain recording callable, so the assertions read its real call
    count. ``errors`` are raised one per call (front to back). Once drained the op
    returns ``result``.
    """

    def __init__(self, errors: list[Exception], result: object = "ok") -> None:
        self._errors = list(errors)
        self._result = result
        self.calls = 0

    def __call__(self) -> object:
        self.calls += 1
        if self._errors:
            raise self._errors.pop(0)
        return self._result


class _RecordingManager(ClickHouseManager):
    """Manager that COUNTS reconnects (observes real behaviour, calls through)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.reconnects = 0

    def _reconnect(self) -> None:
        self.reconnects += 1
        super()._reconnect()  # real teardown - a safe no-op with no live client


class _FakeCloudService:
    """External CH Cloud lifecycle double (sanctioned external-service exception).

    Records the billable ``start()`` and returns a REAL CloudServiceStatus - it
    never opens a socket, so no paid instance is ever touched.
    """

    def __init__(self, state: str = "stopped") -> None:
        self._state = state
        self.start_calls = 0
        self.status_calls = 0

    def status(self) -> CloudServiceStatus:
        self.status_calls += 1
        return CloudServiceStatus(id="svc-test", name="dfe", state=self._state)

    def start(self) -> CloudServiceStatus:
        self.start_calls += 1
        self._state = "starting"
        return CloudServiceStatus(id="svc-test", name="dfe", state=self._state)


def _settings(
    *,
    autowake: bool = False,
    enabled: bool = True,
    budget: float = 1.0,
    waking_budget: float = 1000.0,
    wait_initial: float = 1.0,
    wait_max: float = 1.0,
    wait_multiplier: float = 1.0,
) -> DFESettings:
    settings = DFESettings(env="test")
    settings.clickhouse.resilience = ClickHouseResilienceSettings(
        enabled=enabled,
        wait_initial=wait_initial,
        wait_max=wait_max,
        wait_multiplier=wait_multiplier,
        budget_seconds=budget,
        waking_budget_seconds=waking_budget,
    )
    settings.clickhouse.cloud.autowake = autowake
    return settings


def _manager(settings: DFESettings, *, clock: _Clock, cloud=None) -> _RecordingManager:
    return _RecordingManager(
        {},
        settings=settings,
        sleep=clock.sleep,
        now=clock.now,
        cloud_service=cloud,
    )


def _conn_err() -> ConnectionError:
    return ConnectionError("connection refused")


def _rate_limited() -> Exception:
    return Exception("Code: 202. DB::Exception: Too many simultaneous queries")


def _syntax_err() -> Exception:
    return Exception("Code: 62. DB::Exception: Syntax error")


class TestTransientRecovery:
    def test_connection_outage_reconnects_then_recovers(self):
        clock = _Clock()
        mgr = _manager(_settings(), clock=clock)
        op = _FlakyOp([_conn_err()], result="rows")

        result = mgr.run_resilient(op)

        assert result == "rows"
        assert op.calls == 2  # first raised, retry succeeded
        assert mgr.reconnects == 1  # a CONNECTION outage rebuilds the client
        assert mgr._get_resilience().state is OutageState.HEALTHY

    def test_rate_limit_backs_off_without_reconnect(self):
        clock = _Clock()
        mgr = _manager(_settings(), clock=clock)
        op = _FlakyOp([_rate_limited()], result="rows")

        result = mgr.run_resilient(op)

        assert result == "rows"
        assert op.calls == 2
        assert mgr.reconnects == 0  # the connection is fine - do NOT reconnect
        assert mgr._get_resilience().state is OutageState.HEALTHY


class TestNonTransient:
    def test_query_error_surfaces_immediately(self):
        clock = _Clock()
        mgr = _manager(_settings(), clock=clock)
        op = _FlakyOp([_syntax_err()], result="unreached")

        with pytest.raises(Exception) as excinfo:
            mgr.run_resilient(op)

        assert "Code: 62" in str(excinfo.value)
        assert not isinstance(excinfo.value, ServiceUnavailable)
        assert op.calls == 1  # never retried
        assert mgr.reconnects == 0


class TestBudgetExhaustion:
    def test_persistent_outage_raises_service_unavailable(self):
        clock = _Clock()
        # Short budget, no auto-wake -> a persistent connection outage dies as 503.
        mgr = _manager(_settings(budget=1.0), clock=clock)
        op = _FlakyOp([_conn_err() for _ in range(50)], result="unreached")

        with pytest.raises(ServiceUnavailable) as excinfo:
            mgr.run_resilient(op)

        assert excinfo.value.waking is False
        assert mgr._get_resilience().state is OutageState.DEAD
        assert mgr.reconnects >= 1  # tried to reconnect before giving up


class TestAutowakeHook:
    def test_autowake_fires_and_extends_budget_to_recover(self):
        clock = _Clock()
        cloud = _FakeCloudService(state="stopped")
        # Short base budget (1s) but a generous waking budget: without the wake the
        # 5-failure outage would exhaust the base budget. WITH it, it recovers.
        mgr = _manager(
            _settings(autowake=True, budget=1.0, waking_budget=1000.0),
            clock=clock,
            cloud=cloud,
        )
        op = _FlakyOp([_conn_err() for _ in range(5)], result="rows")

        result = mgr.run_resilient(op)

        assert result == "rows"
        assert cloud.start_calls == 1  # the billable resume fired exactly once
        assert mgr._get_resilience().state is OutageState.HEALTHY

    def test_without_autowake_same_outage_dies(self):
        # Companion to the above: identical outage + base budget, hook NOT wired ->
        # the short budget is exhausted, proving the wake is what saved it.
        clock = _Clock()
        cloud = _FakeCloudService(state="stopped")
        mgr = _manager(
            _settings(autowake=False, budget=1.0, waking_budget=1000.0),
            clock=clock,
            cloud=cloud,
        )
        op = _FlakyOp([_conn_err() for _ in range(5)], result="rows")

        with pytest.raises(ServiceUnavailable):
            mgr.run_resilient(op)

        # autowake off -> on_connect_failure is None -> the Cloud hook is untouched.
        assert cloud.start_calls == 0
        assert cloud.status_calls == 0


class TestDisabled:
    def test_disabled_resilience_runs_once_and_raises(self):
        clock = _Clock()
        mgr = _manager(_settings(enabled=False), clock=clock)
        op = _FlakyOp([_conn_err()], result="unreached")

        with pytest.raises(ConnectionError):
            mgr.run_resilient(op)

        assert op.calls == 1  # no retry when disabled
        assert mgr.reconnects == 0

    def test_disabled_resilience_passes_through_success(self):
        clock = _Clock()
        mgr = _manager(_settings(enabled=False), clock=clock)
        op = _FlakyOp([], result="rows")

        assert mgr.run_resilient(op) == "rows"
        assert op.calls == 1


class _SlowSettings:
    """Real settings whose ClickHouse block is read by two callers at once, where they can be."""

    def __init__(self, settings: DFESettings) -> None:
        self._settings = settings
        self._both = threading.Barrier(2)

    @property
    def clickhouse(self):
        # Broken where the callers take turns, which is what a build under a lock does.
        with contextlib.suppress(threading.BrokenBarrierError):
            self._both.wait(timeout=1)
        return self._settings.clickhouse


@pytest.mark.parametrize(
    "build",
    [
        lambda manager: manager._get_resilience(),
        lambda manager: manager.get_bounded_client(1.0)._run_resilient.__self__,
    ],
    ids=["data-plane", "bounded"],
)
def test_first_calls_at_once_share_one_resilience(build):
    """Two of them would hold two outages over the one pooled client."""
    manager = _manager(_settings(), clock=_Clock())
    manager._settings = cast("DFESettings", _SlowSettings(manager._settings))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(build, [manager, manager])

    assert first is second


def _answer_not_tls(server: socket.socket) -> None:
    """Answer every connection with a plain HTTP refusal until *server* closes."""
    with contextlib.suppress(OSError):
        while True:
            connection, _ = server.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")


class TestAnOutageInTheLog:
    """A caller that retries for an hour writes a line when the outage starts, not one a try."""

    @staticmethod
    def _lines(sink: list) -> list[tuple[str, str]]:
        return [
            (record["level"].name, record["message"])
            for record in sink
            if record["name"] == "dfe_engine.clickhouse.clickhouse_manager"
        ]

    @pytest.fixture
    def sink(self):
        records: list = []
        handler = logger.add(lambda message: records.append(message.record), level="INFO")
        yield records
        logger.remove(handler)

    def test_a_long_outage_is_one_error(self, sink, caplog):
        clock = _Clock()
        manager = ClickHouseManager(
            {"ch_host": "127.0.0.1", "ch_port": 1, "ch_secure": False},
            settings=_settings(),
            sleep=clock.sleep,
            now=clock.now,
        )
        client = manager.get_bounded_client(5.0)

        with caplog.at_level(logging.WARNING):
            for _ in range(20):
                with pytest.raises(ServiceUnavailable):
                    client.query("SELECT 1")

        lines = self._lines(sink)
        assert [level for level, _ in lines].count("ERROR") == 1
        # The first try says what it dials, and its pool is dropped.
        assert len(lines) <= 5
        assert caplog.records == []

    def test_each_cause_is_logged_once_an_outage(self, sink, monkeypatch):
        """An outage that alternates between two causes is still two lines, not one a try."""
        refused = ConnectionRefusedError("refused")
        denied = RuntimeError("Code: 516. DB::Exception: Authentication failed")
        script = [refused, refused, denied, denied, refused, object(), refused, refused]

        def connect(**_params):
            answer = script.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr("clickhouse_connect.get_client", connect)
        manager = ClickHouseManager({"ch_secure": False}, settings=_settings())
        for _ in range(8):
            with contextlib.suppress(ConnectionRefusedError, RuntimeError):
                manager._live_client()
            manager._client = None

        errors = [message for level, message in self._lines(sink) if level == "ERROR"]
        assert [message.rsplit(": ", 1)[1] for message in errors] == [
            "refused",
            "Authentication failed",
            "refused",
        ]

    def test_causes_that_are_all_no_connection_are_told_apart(self, sink):
        """The driver raises one type for each of the first three."""
        with socket.create_server(("127.0.0.1", 0)) as plain:
            threading.Thread(target=_answer_not_tls, args=(plain,), daemon=True).start()
            port = plain.getsockname()[1]
            manager = ClickHouseManager({}, settings=_settings())
            for target in (
                {"ch_port": 1, "ch_secure": False},
                {"ch_host": "no-such-host.invalid", "ch_secure": False},
                {"ch_port": port, "ch_secure": True},
                {"ch_port": port, "ch_secure": False},
                {"ch_port": port, "ch_secure": True, "ch_ca_cert": "/nonexistent/ca.pem"},
            ):
                manager.target_config_data = {"ch_host": "127.0.0.1", **target}
                for _ in range(2):
                    with pytest.raises(Exception):
                        manager._live_client()

        assert [level for level, _ in self._lines(sink)].count("ERROR") == 5

    def test_a_failure_told_after_a_later_success_does_not_hide_the_next_outage(
        self, sink, monkeypatch
    ):
        """The connect that fails lets another thread in before it records why it failed."""
        script: list = [ConnectionRefusedError("late"), object(), ConnectionRefusedError("next")]

        def connect(**_params):
            answer = script.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr("clickhouse_connect.get_client", connect)
        manager = ClickHouseManager({"ch_secure": False}, settings=_settings())
        judge = clickhouse_manager.classify

        def let_another_in(exc):
            if len(script) == 2:
                other = threading.Thread(target=manager._live_client)
                other.start()
                other.join(10)
            return judge(exc)

        monkeypatch.setattr(clickhouse_manager, "classify", let_another_in)
        with pytest.raises(ConnectionRefusedError, match="late"):
            manager._live_client()
        assert manager._client is not None
        manager._client = None
        with pytest.raises(ConnectionRefusedError, match="next"):
            manager._live_client()

        errors = [message for level, message in self._lines(sink) if level == "ERROR"]
        assert [message.rsplit(": ", 1)[1] for message in errors] == ["late", "next"]

    @pytest.mark.parametrize("connected", [False, True], ids=["never connected", "went away"])
    def test_a_minute_of_readiness_polls_is_one_error_at_most(self, sink, caplog, connected):
        """Kubernetes polls every 10 s by default, and the driver's ping has no query id."""
        manager = ClickHouseManager(
            {"ch_host": "127.0.0.1", "ch_port": 1, "ch_secure": False}, settings=_settings()
        )
        if connected:
            pool = resolve_clickhouse_tls(
                secure=False,
                ca_cert=None,
                host="127.0.0.1",
                outbound=manager._settings.outbound_tls("clickhouse"),
            ).pool_manager()
            driver = SimpleNamespace(ping=lambda: pool.request("GET", "http://127.0.0.1:1/ping"))
            manager._client = cast("Client", driver)

        with caplog.at_level(logging.WARNING):
            assert [manager.ping() for _ in range(6)] == [False] * 6

        errors = [level for level, _ in self._lines(sink) if level != "INFO"]
        assert errors == ([] if connected else ["ERROR"])
        assert caplog.records == []
