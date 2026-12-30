#  Project:      dfe-engine
#  File:         tests/unit/test_clickhouse/test_wrapper_writes.py
#  Purpose:      The engine's ClickHouse client can WRITE rows, not only read them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""``ClickHouseClientWrapper`` is the only client the engine hands out, so a hunt
coordinator built over it must be able to insert rows, not only query them.
"""

import json
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from prometheus_client.parser import text_string_to_metric_families
from scalo.metrics import create_metrics

from dfe_engine.clickhouse.attribution import tags_context
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.org_fence import _runner_manager
from dfe_engine.query.datasources.clickhouse import ClickHouseAdapter


class _RecordingConnectClient:
    """A clickhouse-connect-shaped client that records calls instead of connecting.

    Not a mock of engine code - it stands in for the external driver at the only
    boundary a unit test cannot cross, and every assertion reads its real record.
    """

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list, dict]] = []
        self.commands: list[tuple[str, Any]] = []

    def insert(self, table, data, **kwargs):
        self.inserts.append((table, data, kwargs))
        return None

    def query(self, sql, **_kwargs):
        return SimpleNamespace(result_rows=[])

    def command(self, sql, parameters=None, **_kwargs):
        self.commands.append((sql, parameters))
        return None


class _BusyOnce(_RecordingConnectClient):
    """A server whose first query is turned away for running too many at once."""

    result_rows: ClassVar[list[tuple[int]]] = [(1,)]

    def __init__(self) -> None:
        super().__init__()
        self._is_busy = True

    def query(self, _query, *_args, **_kwargs):
        if self._is_busy:
            self._is_busy = False
            raise DatabaseError("Code: 202. DB::Exception: Too many simultaneous queries")
        return self


@pytest.fixture
def wrapper_over_recorder():
    """The engine's wrapper with a recording driver client underneath it."""
    manager = ClickHouseManager()
    recorder = _RecordingConnectClient()
    # Stand in for the driver client so nothing connects. The wrapper resolves it live.
    manager._client = cast("Any", recorder)
    return manager.get_clickhouse_client(), recorder


def test_the_api_client_can_insert_rows(wrapper_over_recorder):
    client, recorder = wrapper_over_recorder
    client.insert("hunt_run", [["h", 1, "requested", 0]], column_names=["a"], database="dfe")
    table, data, kwargs = recorder.inserts[0]
    assert table == "hunt_run"
    assert data == [["h", 1, "requested", 0]]
    assert kwargs["column_names"] == ["a"]
    assert kwargs["database"] == "dfe"


def test_a_coordinator_over_the_api_client_queues_a_run(wrapper_over_recorder):
    client, recorder = wrapper_over_recorder
    ChCoordinator(client, database="dfe").request_run("visible_hunt", 1_700_000_000)
    table, data, kwargs = recorder.inserts[0]
    assert table == "hunt_run"
    assert data == [["visible_hunt", 1_700_000_000, "requested", 0]]
    assert kwargs["column_names"] == ["hunt_id", "fire", "status", "rows_written"]
    assert kwargs["database"] == "dfe"


def test_a_coordinator_over_the_api_client_records_a_completed_run(wrapper_over_recorder):
    client, recorder = wrapper_over_recorder
    ChCoordinator(client, database="dfe").record_run("visible_hunt", 42, 7)
    [(sql, bound)] = recorder.commands
    assert sql.startswith("INSERT INTO `dfe`.hunt_run ")
    assert (bound["hunt_id"], bound["fire"]) == ("visible_hunt", 42)
    assert (bound["status"], bound["rows_written"]) == ("completed", 7)


def test_an_insert_carries_the_attribution_tag(wrapper_over_recorder):
    client, recorder = wrapper_over_recorder
    with tags_context(tenant_id="acme", feature="hunts"):
        client.insert("hunt_run", [["h", 1, "requested", 0]], database="dfe")
    _table, _data, kwargs = recorder.inserts[0]
    assert json.loads(kwargs["settings"]["log_comment"])["tenant_id"] == "acme"


def _calls(metrics, metric: str) -> dict[tuple[str, str], float]:
    """The metric's value for each operation and status."""
    return {
        (sample.labels["operation"], sample.labels["status"]): sample.value
        for family in text_string_to_metric_families(metrics.metrics_text)
        for sample in family.samples
        if sample.name.endswith(metric)
    }


@pytest.fixture
def metrics(monkeypatch):
    """A metrics manager set the way the API's startup sets it."""
    backend = create_metrics("test", backend="prometheus", enable_auto_update=False)
    monkeypatch.setattr(ClickHouseManager, "metrics", backend)
    return backend


def test_each_attempt_at_a_call_is_counted_and_timed(metrics):
    manager = ClickHouseManager(sleep=lambda _seconds: None)
    manager._client = cast("Any", _BusyOnce())
    client = manager.get_clickhouse_client()

    client.query("SELECT 1")
    client.execute("SELECT 1")
    client.insert("hunt_run", [["h"]])

    attempts = {
        ("query", "error"): 1,
        ("query", "success"): 2,
        ("insert", "success"): 1,
    }
    assert _calls(metrics, "db_query_total") == attempts
    assert _calls(metrics, "db_query_duration_seconds_count") == attempts


def _view_manager() -> ClickHouseManager:
    return ClickHouseAdapter("clickhouse", {"ch_username": "view_reader"}).manager


def _preview_manager() -> ClickHouseManager:
    return _runner_manager.__wrapped__((("ch_username", "hunt_runner"),))


@pytest.mark.parametrize("build", [_view_manager, _preview_manager], ids=["view", "preview"])
def test_a_call_through_another_users_client_is_counted(metrics, build):
    manager = build()
    manager._client = cast("Any", _RecordingConnectClient())

    manager.get_clickhouse_client().insert("hunt_run", [["h"]])

    assert _calls(metrics, "db_query_total") == {("insert", "success"): 1}
