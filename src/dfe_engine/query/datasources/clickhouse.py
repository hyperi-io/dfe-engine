#  Project:      dfe-engine
#  File:         src/dfe_engine/query/datasources/clickhouse.py
#  Purpose:      ClickHouse datasource adapter
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""ClickHouse datasource adapter using clickhouse-connect."""

import re
from typing import Any, override

from clickhouse_connect.driver.exceptions import DatabaseError

from dfe_engine.query.datasources import DatasourceAdapter, register_adapter
from dfe_engine.query.models import ExplainPlan, ExplainStep, ExplainStepType


class RestrictedReaderUnavailableError(Exception):
    """The restricted reader has no password yet, so views cannot run as it."""


def restricted_password(settings: Any) -> str:
    """The restricted reader's password: the configured one, else the minted user's own."""
    qv = settings.query_views
    if qv.restricted_password:
        return qv.restricted_password
    from dfe_engine.governance.ch.bootstrap import service_user_password

    return service_user_password(settings, qv.restricted_user)


def _estimated_rows(estimate: Any) -> int | None:
    """Rows EXPLAIN ESTIMATE expects the query to read. None when it lists no MergeTree read."""
    if not estimate.result_rows:
        return None
    rows_at = list(estimate.column_names).index("rows")
    return sum(int(row[rows_at]) for row in estimate.result_rows)


@register_adapter("clickhouse")
class ClickHouseAdapter(DatasourceAdapter):
    """ClickHouse datasource adapter using clickhouse-connect."""

    def __init__(self, target: str, config: dict[str, Any] | None = None):
        super().__init__(target, config)
        self._manager = None
        self._restricted_manager = None
        self._restricted_client = None

    @property
    def manager(self):
        """This adapter's ClickHouseManager, built on first use.

        A config gets a manager of its own, which ``close()`` cleans up. With no config
        the adapter uses the process-wide manager the engine seeds at startup, and never
        closes it.
        """
        if self._manager is None:
            from dfe_engine.clickhouse import ClickHouseManager

            if self.config:
                self._manager = ClickHouseManager(self.config)
            else:
                self._manager = ClickHouseManager.get_instance()
        return self._manager

    def get_restricted_client(self, settings: Any = None) -> Any:
        """Get a restricted client for parameterized view execution.

        Args:
            settings: The engine settings. None reads the process-wide ones.

        Returns:
            A client authenticated as ``query_views.restricted_user``, whose queries
            reconnect and give up as the engine's own do.

        Raises:
            RestrictedReaderUnavailableError: When the reader has no password yet.
            ServiceUnavailable: When ClickHouse cannot be reached within the budget.
        """
        if self._restricted_client is None:
            from dfe_engine.clickhouse import ClickHouseManager
            from dfe_engine.settings import get_settings

            settings = settings or get_settings()
            ch = settings.clickhouse
            qv = settings.query_views
            password = restricted_password(settings)
            if not password:
                raise RestrictedReaderUnavailableError(
                    f"ClickHouse user {qv.restricted_user!r} has no password yet"
                )
            manager = ClickHouseManager(
                {
                    "ch_host": ch.host,
                    "ch_port": ch.port,
                    "ch_username": qv.restricted_user,
                    "ch_password": password,
                    "ch_secure": ch.secure,
                    "ch_ca_cert": ch.ca_cert,
                },
                settings=settings,
                database=ch.database,
            )
            # Connected now, so a server that cannot be reached is a 503 here.
            try:
                manager.run_resilient(manager._live_client)
            except Exception:
                manager.close()
                raise
            self._restricted_manager = manager
            self._restricted_client = manager.get_clickhouse_client()

        return self._restricted_client

    def execute(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        timeout_seconds: int = 30,
        max_rows: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Execute a read-only query and return (rows, column_names).

        The query runs as the engine's own ClickHouse user, which may write, so it
        is sent with ``readonly=1``. ClickHouse then refuses every write and DDL
        statement, any ``INSERT INTO FUNCTION`` (``url()``, ``file()``, ``s3()``,
        ...), any read through ``url()``, and any ``SETTINGS`` clause in the query.
        ``readonly=2`` would allow those table-function writes and reads. The
        ``max_execution_time`` sent with the query still applies.

        Only a user free to change ``readonly`` can be sent it. For one whose profile
        sets ``readonly=2``, such as ``dfe_query_reader``, clickhouse-connect refuses
        the setting before sending and ClickHouse refuses it as READONLY.
        """
        client = self.manager.get_clickhouse_client()

        settings: dict[str, Any] = {"max_execution_time": timeout_seconds}
        if max_rows is not None:
            # ClickHouse stops at the block that passes the cap, so the result is bounded server-side.
            settings |= {"max_result_rows": max_rows, "result_overflow_mode": "break"}
        settings["readonly"] = 1
        result = client.query(query, parameters=params or {}, settings=settings)

        columns = list(result.column_names)
        rows = [dict(zip(columns, row, strict=True)) for row in result.result_rows[:max_rows]]
        if not columns:
            columns = self._describe_columns(client, query, params, settings)
        return rows, columns

    def _describe_columns(
        self, client: Any, query: str, params: dict[str, Any] | None, settings: dict[str, Any]
    ) -> list[str]:
        """Column names of a query that returned no rows, from ClickHouse's analysis of it.

        ClickHouse sends no Native block for an empty result, so the names are not in the
        response. DESCRIBE analyses the query without running it. A statement it cannot
        wrap, such as SHOW or one with a FORMAT clause, has no names to give.
        """
        # The newline ends a trailing line comment before the closing parenthesis.
        described_sql = f"DESCRIBE TABLE (\n{query.rstrip().rstrip(';')}\n)"
        try:
            described = client.query(described_sql, parameters=params or {}, settings=settings)
        except DatabaseError:
            return []
        return [str(row[0]) for row in described.result_rows]

    def explain(
        self,
        query: str,
        params: dict[str, Any] | None = None,
    ) -> ExplainPlan:
        """Get EXPLAIN plan from ClickHouse.

        Every EXPLAIN is sent with ``readonly=1``, as ``execute`` is: without it,
        analysing a query over ``url()`` connects to the remote host to infer the
        file's structure. As there, a user held at ``readonly=2`` has it refused.
        """
        client = self.manager.get_clickhouse_client()
        settings = {"readonly": 1}

        explain_query = f"EXPLAIN PLAN {query}"
        try:
            result = client.query(explain_query, parameters=params or {}, settings=settings)
            raw_plan = "\n".join(str(row[0]) for row in result.result_rows)
        except Exception:
            explain_query = f"EXPLAIN {query}"
            result = client.query(explain_query, parameters=params or {}, settings=settings)
            raw_plan = "\n".join(str(row[0]) for row in result.result_rows)

        steps = self._parse_explain_plan(raw_plan)

        try:
            estimate = client.query(
                f"EXPLAIN ESTIMATE {query}", parameters=params or {}, settings=settings
            )
            total_rows = _estimated_rows(estimate)
        except Exception:
            total_rows = None

        return ExplainPlan(
            steps=steps,
            total_estimated_rows=total_rows,
            raw_plan=raw_plan,
        )

    def _parse_explain_plan(self, raw_plan: str) -> list[ExplainStep]:
        steps = []
        for line in raw_plan.split("\n"):
            line = line.strip()
            if not line:
                continue
            step_type = self._classify_step(line)
            steps.append(
                ExplainStep(
                    step_type=step_type,
                    description=line,
                    details=self._extract_details(line),
                )
            )
        return steps

    def _classify_step(self, line: str) -> ExplainStepType:
        line_lower = line.lower()
        if any(kw in line_lower for kw in ["readfrom", "mergetree", "read"]):
            return ExplainStepType.READ
        if any(kw in line_lower for kw in ["filter", "where", "prewhere"]):
            return ExplainStepType.FILTER
        if any(kw in line_lower for kw in ["aggregat", "group"]):
            return ExplainStepType.AGGREGATE
        if any(kw in line_lower for kw in ["sort", "order"]):
            return ExplainStepType.SORT
        if any(kw in line_lower for kw in ["join"]):
            return ExplainStepType.JOIN
        if any(kw in line_lower for kw in ["expression", "project"]):
            return ExplainStepType.PROJECTION
        if any(kw in line_lower for kw in ["limit"]):
            return ExplainStepType.LIMIT
        if any(kw in line_lower for kw in ["union"]):
            return ExplainStepType.UNION
        return ExplainStepType.UNKNOWN

    def _extract_details(self, line: str) -> dict[str, Any] | None:
        details = {}
        table_match = re.search(r"ReadFrom(?:MergeTree)?\s*\(([^)]+)\)", line)
        if table_match:
            details["table"] = table_match.group(1)
        rows_match = re.search(r"(\d+)\s*rows", line, re.IGNORECASE)
        if rows_match:
            details["estimated_rows"] = int(rows_match.group(1))
        return details if details else None

    @override
    def healthcheck(self) -> bool:
        try:
            client = self.manager.get_clickhouse_client()
            result = client.query("SELECT 1")
            return result.result_rows[0][0] == 1
        except Exception:
            return False

    def close(self) -> None:
        """Close what this adapter opened: its restricted client, and a manager it built."""
        if self._restricted_manager is not None:
            self._restricted_manager.close()
            self._restricted_manager = None
            self._restricted_client = None
        if self._manager is not None and self.config:
            self._manager.close()
        self._manager = None
