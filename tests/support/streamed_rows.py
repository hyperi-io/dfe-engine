#  Project:      dfe-engine
#  File:         tests/support/streamed_rows.py
#  Purpose:      The streaming read for a test's stand-in ClickHouse client
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Serve ``query_row_block_stream`` from a stand-in client's own ``query``."""

import contextlib
from collections.abc import Generator, Iterator
from typing import Any, Protocol


class _Queries(Protocol):
    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any: ...


class StreamsQueryRows:
    """Mix into a stand-in ClickHouse client that answers ``query`` with ``result_rows``."""

    @contextlib.contextmanager
    def query_row_block_stream(
        self: _Queries, sql: str, parameters: Any = None, settings: Any = None
    ) -> Generator[Iterator[list[Any]]]:
        """Yield the rows ``query`` answers as one block."""
        result = self.query(sql, parameters=parameters, settings=settings)
        yield iter([list(result.result_rows)])
