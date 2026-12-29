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
from typing import Any, ClassVar, cast

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from prometheus_client.parser import text_string_to_metric_families
from scalo.metrics import create_metrics

from dfe_engine.clickhouse.attribution import tags_context
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.hunts.ch_coordinator import ChCoordinator


class _RecordingConnectClient:
    """A clickhouse-connect-shaped client that records calls instead of connecting.

    Not a mock of engine code - it stands in for the external driver at the only
    boundary a unit test cannot cross, and every assertion reads its real record.
    """

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list, dict]] = []

    def insert(self, table, data, **kwargs):
        self.inserts.append((table, data, kwargs))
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
    table, data, _kwargs = recorder.inserts[0]
    assert table == "hunt_run"
    assert data == [["visible_hunt", 42, "completed", 7, "", 0.0, 0, ""]]


def test_an_insert_carries_the_attribution_tag(wrapper_over_recorder):
    client, recorder = wrapper_over_recorder
    with tags_context(tenant_id="acme", feature="hunts"):
        client.insert("hunt_run", [["h", 1, "requested", 0]], database="dfe")
    _table, _data, kwargs = recorder.inserts[0]
    assert json.loads(kwargs["settings"]["log_comment"])["tenant_id"] == "acme"


def test_each_attempt_at_a_call_is_counted_and_timed():
    metrics = create_metrics("test", backend="prometheus", enable_auto_update=False)
    manager = ClickHouseManager(sleep=lambda _seconds: None)
    manager.metrics = metrics
    manager._client = cast("Any", _BusyOnce())
    client = manager.get_clickhouse_client()

    client.query("SELECT 1")
    client.execute("SELECT 1")
    client.insert("hunt_run", [["h"]])

    counted = {
        (sample.labels["operation"], sample.labels["status"]): sample.value
        for family in text_string_to_metric_families(metrics.metrics_text)
        for sample in family.samples
        if sample.name.endswith("db_query_total")
    }
    assert counted == {
        ("query", "error"): 1,
        ("query", "success"): 2,
        ("insert", "success"): 1,
    }
