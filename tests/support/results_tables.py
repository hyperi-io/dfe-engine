#  Project:      dfe-engine
#  File:         tests/support/results_tables.py
#  Purpose:      A ClickHouse double holding the tables a hunt may write detections to
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The ClickHouse a hunt write checks its results table and its rules against."""

from collections.abc import Mapping, Sequence
from types import SimpleNamespace

from dfe_engine.hunts.hunt_output import HuntResultSchema

INSERT_COLUMNS = HuntResultSchema().insert_columns()


class ResultsTables:
    """Reports the columns each table holds, and plans every rule unless told to refuse one.

    Attributes:
        tables: The columns each ``(database, table)`` holds.
        fenced: Each ``(database, table)`` given its row policy, in order.
    """

    def __init__(self) -> None:
        self.tables: dict[tuple[str, str], list[str]] = {("dfe", "detection"): list(INSERT_COLUMNS)}
        self.fenced: list[tuple[str, str]] = []
        self.plan_error: Exception | None = None
        self.plan_refused_table: str | None = None
        self.unreadable = False

    def hold(self, table: str, columns: Sequence[str] = INSERT_COLUMNS) -> None:
        """Hold ``table`` in the data database, with every column the runner writes by default."""
        self.tables[("dfe", table)] = list(columns)

    def fence(
        self,
        _client,
        *,
        database: str,
        tables: list[str],
        ahead: Mapping[str, bool],
        require_reads: bool = False,
    ) -> int:
        """Stand in for the reconciler's ``fence_tables``, for tables made or still to be made."""
        assert list(ahead) == tables
        assert require_reads
        self.fenced += [(database, table) for table in tables]
        return len(tables)

    def command(self, cmd: str, *_args, **_kwargs) -> str:
        """Answer EXPLAIN PLAN, refusing it when ``plan_error`` is set.

        With ``plan_refused_table`` set, only a plan of that table is refused.
        """
        if self.unreadable:
            raise ConnectionError("clickhouse is down")
        refused = self.plan_refused_table is None or self.plan_refused_table in cmd
        if cmd.startswith("EXPLAIN PLAN") and self.plan_error is not None and refused:
            raise self.plan_error
        return ""

    def query(self, sql: str, parameters: dict | None = None, **_kwargs) -> SimpleNamespace:
        """Answer the column read or the engine read of the table the parameters name."""
        if self.unreadable:
            raise ConnectionError("clickhouse is down")
        named = parameters or {}
        columns = self.tables.get((named["db"], named["tbl"]), [])
        if "system.tables" in sql:
            return SimpleNamespace(result_rows=[("MergeTree",)] if columns else [])
        return SimpleNamespace(result_rows=[(name, "String") for name in columns])
