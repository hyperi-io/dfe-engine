#  Project:      dfe-engine
#  File:         tests/integration/test_sampler_byte_cap.py
#  Purpose:      A sample read over a real ClickHouse stops at its byte cap
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The recent and random sample reads hold no more rows than their byte cap allows."""

import uuid

import pytest

from dfe_engine.sampling import clickhouse_reader as ch_reader

pytestmark = pytest.mark.integration

ROWS = 400
ROW_BYTES = 16 * 1024
EVERY_ROW = ROWS * ROW_BYTES


@pytest.fixture
def wide_table(ch_client):
    """A table of ROWS rows, each a ``_json`` of about ROW_BYTES."""
    table = f"sampler_cap_{uuid.uuid4().hex[:8]}"
    ch_client.command(
        f"CREATE TABLE {table} (_json String, _timestamp_load DateTime64(3)) "
        "ENGINE = MergeTree ORDER BY _timestamp_load"
    )
    ch_client.command(
        f"INSERT INTO {table} SELECT concat('{{\"pad\":\"', repeat('x', {ROW_BYTES}), "
        f"'\"}}'), now64(3) + number FROM numbers({ROWS})"
    )
    yield table
    ch_client.command(f"DROP TABLE IF EXISTS {table}")


@pytest.mark.parametrize("read", ["recent", "random"])
@pytest.mark.parametrize(
    ("max_bytes", "capped"),
    [
        pytest.param(EVERY_ROW * 4, False, id="cap-above-the-result"),
        pytest.param(EVERY_ROW // 8, True, id="cap-under-the-result"),
    ],
)
def test_a_sample_read_stops_at_its_byte_cap(ch_client, wide_table, read, max_bytes, capped):
    common = {
        "limit": ROWS,
        "where": "",
        "params": {},
        "max_execution_time": 30,
        "max_bytes": max_bytes,
    }
    if read == "recent":
        lines, stopped = ch_reader.read_recent(
            ch_client, wide_table, timestamp_field="_timestamp_load", **common
        )
    else:
        lines, stopped = ch_reader.read_random(ch_client, wide_table, seed=7, **common)

    held = sum(len(line) for line in lines)
    assert stopped is capped
    if capped:
        assert 0 < len(lines) < ROWS
        assert held <= max_bytes
    else:
        assert len(lines) == ROWS
