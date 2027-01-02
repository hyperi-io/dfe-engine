#  Project:      dfe-engine
#  File:         tests/unit/test_query/test_direct_sql.py
#  Purpose:      Reading ClickHouse's answer to direct SQL, whichever way it is cut up
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the engine makes of the bytes ClickHouse 26.8 sends for one statement."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterable

import httpx2
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from dfe_engine.query.direct_sql import (
    DirectSqlResult,
    RowTooBigError,
    _collect,
    _read_rows,
    reason_without_sql,
)

HEADER = b'["n"]\n["String"]\n'
ROWS = HEADER + b'["a"]\n["b"]\n["c"]\n'
THROWN = (
    "Code: 395. DB::Exception: Value passed to 'throwIf' function is non-zero:\n[line two]: "
    "while executing 'FUNCTION throwIf(equals(number, 3) :: 1)'. "
    "(FUNCTION_THROW_IF_VALUE_IS_NON_ZERO) (version 26.8.66.20 (official build))"
)
LATE = (
    "\r\n__exception__\r\nabcdefghijklmnop\r\n"
    f"{THROWN}\n{len(THROWN) + 1} abcdefghijklmnop\r\n__exception__\r\n"
).encode()


def read(
    chunks: Iterable[bytes], *, limit: int = 3, max_bytes: int = 10_000, hangs_up: bool = False
) -> DirectSqlResult:
    """Read *chunks* as one answer, which ends with the connection dropped if *hangs_up*."""

    async def sent() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk
        if hangs_up:
            raise httpx2.RemoteProtocolError("peer closed connection")

    body, hung_up = asyncio.run(_collect(sent(), max_bytes=max_bytes, max_lines=limit + 2))
    return _read_rows(body, hung_up, limit=limit, max_bytes=max_bytes)


def whole(body: bytes) -> list[bytes]:
    return [body]


def byte_by_byte(body: bytes) -> list[bytes]:
    return [body[i : i + 1] for i in range(len(body))]


@pytest.mark.parametrize("cut", [whole, byte_by_byte])
class TestAnAnswer:
    @pytest.mark.parametrize(
        ("limits", "values", "has_more"),
        [
            pytest.param({}, "abc", False, id="all-of-it"),
            pytest.param({"limit": 2}, "ab", True, id="row-limit"),
            pytest.param({"max_bytes": len(ROWS)}, "abc", False, id="exactly-the-bytes"),
            pytest.param({"max_bytes": len(ROWS) - 1}, "ab", True, id="byte-limit"),
        ],
    )
    def test_rows_stop_at_the_first_limit(self, cut, limits, values, has_more):
        result = read(cut(ROWS), **limits)

        assert result == DirectSqlResult([{"n": v} for v in values], ["n"], has_more)

    def test_a_first_row_over_the_byte_limit_is_refused(self, cut):
        with pytest.raises(RowTooBigError):
            read(cut(ROWS), max_bytes=len(HEADER) + 2)

    @pytest.mark.parametrize(
        ("limit", "cut_row"),
        [(3, b""), (50, b""), (50, b'["secret')],
        ids=["at-the-limit", "after-a-row", "within-a-row"],
    )
    def test_an_error_after_rows_is_clickhouses_own(self, cut, limit, cut_row):
        with pytest.raises(DatabaseError) as caught:
            read(cut(ROWS + cut_row + LATE), limit=limit, hangs_up=True)

        assert str(caught.value) == THROWN
        assert caught.value.name == "FUNCTION_THROW_IF_VALUE_IS_NON_ZERO"

    @pytest.mark.parametrize("sent", [ROWS, ROWS + b'["d'], ids=["after-a-row", "within-a-row"])
    def test_a_dropped_connection_is_no_full_result(self, cut, sent):
        with pytest.raises(httpx2.RemoteProtocolError):
            read(cut(sent), limit=50, hangs_up=True)


def test_an_answer_that_is_no_rows_is_not_repeated():
    with pytest.raises(DatabaseError) as caught:
        read([b"secret\tvalue\nmore\tof it\n"])

    assert "secret" not in str(caught.value)


def test_a_long_row_costs_the_same_however_it_arrives():
    row = json.dumps(["x" * 16_000_000]).encode() + b"\n"
    chunks = [row[i : i + 1024] for i in range(0, len(row), 1024)]
    start = time.process_time()

    result = read([HEADER, *chunks], max_bytes=20_000_000)

    # Copying what is held at each chunk would move over 100 GB.
    assert time.process_time() - start < 2
    assert len(result.rows[0]["n"]) == 16_000_000


@pytest.mark.parametrize(
    "quote",
    [
        ": In scope SELECT secret FROM t",
        ": while executing 'FUNCTION secret(1)'",
        ": While processing secret + 1",
        " (in query: SELECT secret)",
    ],
)
def test_a_logged_reason_leaves_the_statement_out(quote):
    exc = DatabaseError(f"Code: 43. DB::Exception: Illegal type{quote}. (ILLEGAL_TYPE)")

    assert reason_without_sql(exc) == "Code: 43. DB::Exception: Illegal type"
