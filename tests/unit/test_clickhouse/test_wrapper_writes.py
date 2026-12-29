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

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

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
        self.commands: list[tuple[str, Any]] = []

    def insert(self, table, data, **kwargs):
        self.inserts.append((table, data, kwargs))
        return None

    def query(self, sql, **_kwargs):
        return SimpleNamespace(result_rows=[])

    def command(self, sql, parameters=None, **_kwargs):
        self.commands.append((sql, parameters))
        return None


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
