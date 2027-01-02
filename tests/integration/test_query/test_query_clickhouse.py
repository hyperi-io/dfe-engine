"""Integration tests for the query views' ClickHouse connections and exports.

Runs on the integration harness's ClickHouse (``ch_params``), handing the adapter its
connection through ``config`` the way an explicit caller does.
"""

import csv
import io
import json
import socket

import pytest

from dfe_engine.clickhouse import ClickHouseManager
from dfe_engine.query.datasources.clickhouse import ClickHouseAdapter
from dfe_engine.query.models import QueryMetadata
from dfe_engine.query.result import QueryResult

pytestmark = pytest.mark.integration

NAMES = ["Alice", "Bob"]


def _config(ch_params) -> dict:
    """The manager config for the harness's ClickHouse."""
    return {
        "ch_host": ch_params["host"],
        "ch_port": ch_params["port"],
        "ch_username": ch_params["username"],
        "ch_password": ch_params["password"],
        "ch_secure": ch_params["secure"],
    }


@pytest.fixture
def adapter(ch_params):
    """The adapter on the harness's ClickHouse, through the config a caller passes."""
    adapter = ClickHouseAdapter("default", config=_config(ch_params))
    try:
        yield adapter
    finally:
        adapter.close()


@pytest.fixture
def shared_adapter(ch_params):
    """An adapter with no config, on the process-wide manager the engine seeds at startup."""
    ClickHouseManager.reset_instance()
    ClickHouseManager.get_instance(_config(ch_params))
    try:
        yield ClickHouseAdapter("default")
    finally:
        ClickHouseManager.reset_instance()


def _refused_port() -> int:
    """A local port nothing listens on: bound once for its number, then released."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _one(adapter: ClickHouseAdapter) -> list[tuple]:
    """What a query on the adapter's own connection returns."""
    return adapter.manager.get_clickhouse_client().query("SELECT 1").result_rows


class TestTheManagerAnAdapterUses:
    def test_two_configured_adapters_reach_their_own_servers(self, ch_params):
        harness = ClickHouseAdapter("default", config=_config(ch_params))
        refused = {**_config(ch_params), "ch_host": "127.0.0.1", "ch_port": _refused_port()}
        elsewhere = ClickHouseAdapter("default", config=refused)
        try:
            assert harness.manager.ping() is True
            assert elsewhere.manager.ping() is False
        finally:
            harness.close()
            elsewhere.close()

    def test_closing_a_configured_adapter_closes_its_own_client(self, adapter):
        assert _one(adapter) == [(1,)]
        owned = adapter.manager
        adapter.close()
        assert owned._client is None
        assert _one(adapter) == [(1,)]

    def test_an_adapter_with_no_config_uses_the_shared_manager(self, shared_adapter):
        assert shared_adapter.manager is ClickHouseManager.get_instance()

    def test_closing_it_leaves_the_shared_client_open(self, shared_adapter):
        assert _one(shared_adapter) == [(1,)]
        shared_adapter.close()
        shared = ClickHouseManager.get_instance().get_clickhouse_client()
        assert shared.query("SELECT 1").result_rows == [(1,)]
        assert _one(shared_adapter) == [(1,)]


class TestExportsOfRealRows:
    """The export paths get real ClickHouse types: DateTime, Array and Map."""

    @pytest.fixture
    def result(self, ch_client):
        answer = ch_client.query(
            "SELECT * FROM (SELECT 1 AS id, 'Alice' AS name, now() AS seen, ['admin', 'user'] AS tags, "
            "map('org', 'acme', 'role', 'manager') AS metadata "
            "UNION ALL SELECT 2, 'Bob', now(), ['user'], map('org', 'beta')) ORDER BY id"
        )
        columns = list(answer.column_names)
        rows = [dict(zip(columns, row, strict=True)) for row in answer.result_rows]
        metadata = QueryMetadata(
            row_count=len(rows), query_duration_ms=0, query_label="people", datasource="clickhouse"
        )
        return QueryResult(rows=rows, columns=columns, metadata=metadata)

    def test_json(self, result):
        data = json.loads(result.to_json())
        assert [row["name"] for row in data] == NAMES
        assert data[0]["tags"] == ["admin", "user"]
        assert data[0]["metadata"] == {"org": "acme", "role": "manager"}

    def test_csv(self, result):
        rows = list(csv.DictReader(io.StringIO(result.to_csv())))
        assert [row["name"] for row in rows] == NAMES
        assert list(rows[0]) == result.columns
