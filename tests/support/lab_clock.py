#  Project:      dfe-engine
#  File:         tests/support/lab_clock.py
#  Purpose:      A ClickHouse client whose statements read a test's own time
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""ClickHouse on a test's clock, for what is due by the server's."""

from collections.abc import Callable
from typing import Any


class LabClock:
    """The real client, with a test's time wherever a statement asks ClickHouse for its own."""

    def __init__(self, ch: Any, now: Callable[[], int]) -> None:
        self._ch = ch
        self._now = now

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    def command(self, sql: str, **kwargs: Any) -> Any:
        return self._ch.command(self._timed(sql), **kwargs)

    def query(self, sql: str, **kwargs: Any) -> Any:
        return self._ch.query(self._timed(sql), **kwargs)

    def _timed(self, sql: str) -> str:
        return sql.replace("toInt64(now())", f"toInt64({self._now()})")
