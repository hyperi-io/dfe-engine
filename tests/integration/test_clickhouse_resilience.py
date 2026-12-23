#  Project:      dfe-engine
#  File:         tests/integration/test_clickhouse_resilience.py
#  Purpose:      CH manager resilient path against a REAL ClickHouse
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The resilient CH manager exercised against a REAL ClickHouse (no mocks).

Uses the shared ``ch_params`` fixture (tiered: cluster -> remote -> local docker;
skips if none reachable), so every op here runs through scalo's
ReconnectingResilience against a live server: a real SELECT round-trips, a real
non-transient CH error (unknown table) surfaces immediately un-retried, and a
forced reconnect rebuilds a WORKING pooled client. No ClickHouse Cloud (billable)
is touched - auto-wake is covered by the unit doubles.

``insert`` is here for the reason it was missing in the first place: the unit tests
drive it against a recording double, so an AttributeError on the write path can only
be caught by a real server accepting real rows.
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from scalo.resilience import ServiceUnavailable

from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager

pytestmark = pytest.mark.integration


def _manager_cfg(ch_params: dict) -> dict:
    return {
        "ch_host": ch_params["host"],
        "ch_port": ch_params["port"],
        "ch_username": ch_params.get("username"),
        "ch_password": ch_params.get("password", ""),
        "ch_secure": ch_params.get("secure", False),
    }


@pytest.fixture
def manager(ch_params):
    """A ClickHouseManager pointed at the real test CH (own instance, not the singleton)."""
    mgr = ClickHouseManager(_manager_cfg(ch_params))
    try:
        yield mgr
    finally:
        mgr.close()


def test_query_round_trips_through_resilient_wrapper(manager):
    client = manager.get_clickhouse_client()
    result = client.query("SELECT 1")
    assert result.result_rows[0][0] == 1


def test_execute_scalar_through_resilient_wrapper(manager):
    client = manager.get_clickhouse_client()
    rows = client.execute("SELECT 42")
    assert rows[0][0] == 42


def _drops_once(client, meanwhile=lambda: None):
    """An op whose first run loses its connection, after *meanwhile* has run."""
    dropped = []

    def op():
        live = client._client
        if not dropped:
            dropped.append(live)
            meanwhile()
            raise ConnectionError("connection reset by peer")
        return live

    return op


def test_a_bounded_reconnect_leaves_a_client_built_since_the_call_failed(manager):
    """The data plane and a console read lose the one client, and it is rebuilt once."""
    shared = manager.get_clickhouse_client()
    bounded = manager.get_bounded_client(30.0)
    rebuilt = []

    with ThreadPoolExecutor(max_workers=1) as pool:

        def data_plane_recovers():
            op = _drops_once(shared)
            rebuilt.append(pool.submit(shared._run_resilient, op).result())

        used = bounded._run_resilient(_drops_once(bounded, data_plane_recovers))

    assert used is rebuilt[0]


def test_non_transient_ch_error_surfaces_immediately(manager):
    client = manager.get_clickhouse_client()
    # A real UNKNOWN_TABLE / UNKNOWN_IDENTIFIER is a query-logic error: NOT
    # retryable, so it must surface as itself, never as ServiceUnavailable.
    with pytest.raises(Exception) as excinfo:
        client.query("SELECT * FROM __dfe_nonexistent_table_resilience_xyz")
    assert not isinstance(excinfo.value, ServiceUnavailable)


@pytest.fixture
def heartbeat_table(manager):
    """The REAL hunt_runner_heartbeat table, in a throwaway database.

    Rendered from the manifest the schema phase applies, so the insert below writes
    the columns and the engine a deployment actually has -- TTL clause included,
    which is DDL only a real server can accept or reject.
    """
    from dfe_schemas.clickhouse import PlatformProbe

    from dfe_engine.schema.applier import SchemaApplier
    from dfe_engine.schema.plan import render_one

    client = manager.get_clickhouse_client()
    db = f"dfe_hb_{uuid.uuid4().hex[:8]}"
    platform = PlatformProbe(client).platform
    SchemaApplier(client, platform).ensure_database(db)
    table = render_one("data.hunt_runner_heartbeat", data_database=db, platform=platform)
    for statement in table.statements:
        client.command(statement)
    try:
        yield db, table.name
    finally:
        client.command(f"DROP DATABASE IF EXISTS `{db}` SYNC")


def test_the_wrapper_inserts_rows_a_real_clickhouse_reads_back(manager, heartbeat_table):
    db, table = heartbeat_table
    client = manager.get_clickhouse_client()
    runner = f"runner-{uuid.uuid4().hex[:6]}"

    client.insert(
        table,
        [[runner, 1_700_000_000, 5.0]],
        column_names=["runner_id", "seen", "poll_seconds"],
        database=db,
    )

    rows = client.query(
        f"SELECT seen, poll_seconds FROM `{db}`.`{table}` WHERE runner_id = %(r)s",
        parameters={"r": runner},
    ).result_rows
    assert rows == [(1_700_000_000, 5.0)]


def test_a_real_runner_heartbeat_round_trips_through_the_wrapper(manager, heartbeat_table):
    """The API's own liveness read, over rows the coordinator's writer put there."""
    from dfe_engine.hunts.run_status import live_runner_count

    db, _table = heartbeat_table
    client = manager.get_clickhouse_client()
    now = 1_700_000_000
    client.insert(
        "hunt_runner_heartbeat",
        [[f"runner-{uuid.uuid4().hex[:6]}", now, 5.0]],
        column_names=["runner_id", "seen", "poll_seconds"],
        database=db,
    )

    assert live_runner_count(client, db, now) == 1
    # Two polls past its last beat, the same runner no longer counts.
    assert live_runner_count(client, db, now + 60) == 0


def test_two_threads_query_the_shared_client_at_once(manager):
    """The API's handlers run on worker threads over one client. A session would refuse one."""
    import threading

    client = manager.get_clickhouse_client()
    outcomes: list[object] = []

    def query() -> None:
        try:
            outcomes.append(client.query("SELECT sleep(0.5)").result_rows[0][0])
        except Exception as exc:
            outcomes.append(exc)

    threads = [threading.Thread(target=query) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert outcomes == [0, 0]


def test_reconnect_rebuilds_a_working_client(manager):
    client = manager.get_clickhouse_client()
    assert client.query("SELECT 1").result_rows[0][0] == 1

    # Force the resilience reconnect hook (tears the pooled client down) ...
    manager._reconnect()
    assert manager._client is None

    # ... and prove the NEXT op rebuilds a working client against the real server.
    assert client.query("SELECT 2").result_rows[0][0] == 2
    assert manager._client is not None
