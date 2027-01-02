#  Project:      dfe-engine
#  File:         query/direct_sql.py
#  Purpose:      Run a caller's own SQL as one ClickHouse user and read a bounded result
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One caller's statement, sent to ClickHouse as the user that holds it read only.

It goes over ClickHouse's HTTP interface itself, as a clickhouse-connect client first
runs queries of its own as the same user.
"""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx2
from clickhouse_connect.driver.exceptions import DatabaseError
from scalo.concurrency import run_blocking

from dfe_engine.clickhouse.attribution import merge_log_comment
from dfe_engine.clickhouse.role_catalogue import tenant_setting
from dfe_engine.clickhouse.tls import resolve_clickhouse_tls

_FORMAT = "JSONCompactEachRowWithNamesAndTypes"
# Every result opens with a line of names and a line of types.
_HEADER_LINES = 2
_SYNTAX_PLACE = re.compile(r"failed at position (\d+) \((.*?)\)(?= \(line|:|$)", re.DOTALL)
# How ClickHouse 26.8 sends an error once rows have gone out, before it drops the connection.
_LATE_ERROR = re.compile(
    r"\s*__exception__\r\n(?P<tag>\w+)\r\n(?P<text>.*)\n\d+ (?P=tag)\r\n__exception__\s*", re.DOTALL
)
_ERROR_MARK = b"\n__exception__\r\n"
# How ClickHouse 26.8 introduces the part of an error that quotes the statement.
_QUOTES_THE_SQL = re.compile(
    r"[:,.]?\s*\(?\b(?:in scope|in query|while (?:processing|executing))\b", re.IGNORECASE
)
# ClickHouse ends an error with its name and the server version.
_ERROR_NAME = re.compile(r"\(([A-Z][A-Z0-9_]+)\)(?: \(version [^\n]*)?\s*$")
# More than any error ClickHouse writes.
_ERROR_BYTES = 64 * 1024
# What the engine waits past ClickHouse's own time limit, so ClickHouse's error arrives first.
_GRACE_SECONDS = 5


def longest_call_seconds(settings: Any) -> float:
    """The longest one direct SQL request takes, from its caller's rights to its answer."""
    # Two queries each connect and get a grace, and a third grace builds the answer.
    each = settings.clickhouse.interactive_budget_seconds + _GRACE_SECONDS
    return settings.query_views.max_timeout + 2 * each + _GRACE_SECONDS


class RowTooBigError(Exception):
    """The first row alone is over the byte limit, so there is nothing to return."""


@dataclass(frozen=True, slots=True)
class DirectSqlResult:
    """What a statement returned, up to its limits."""

    rows: list[dict[str, Any]]
    columns: list[str]
    has_more: bool


@dataclass(frozen=True, slots=True)
class SessionFacts:
    """What ClickHouse holds a user to, as that user's own session reports it."""

    roles: frozenset[str]
    readonly: int
    tenant_pin: str
    max_execution_time: int


@dataclass(frozen=True, slots=True)
class DirectSqlSession:
    """One ClickHouse user's access, and the quota key its statements count under."""

    settings: Any
    username: str
    password: str = field(repr=False)
    quota_key: str

    async def facts(self) -> SessionFacts:
        """Ask ClickHouse what it holds this user to. It reads no table, so no quota counts it.

        Raises:
            DatabaseError: When ClickHouse refuses the user or the statement.
            httpx2.TransportError: When ClickHouse can't be reached.
        """
        result = await self.run(
            "SELECT currentRoles() AS roles, toUInt8(getSetting('readonly')) AS readonly, "
            f"toString(getSettingOrDefault('{tenant_setting()}', '')) AS pin, "
            "toUInt32(getSetting('max_execution_time')) AS seconds",
            limit=1,
        )
        row = result.rows[0]
        return SessionFacts(
            roles=frozenset(row["roles"]),
            readonly=int(row["readonly"]),
            tenant_pin=row["pin"],
            max_execution_time=int(row["seconds"]),
        )

    async def run(
        self,
        sql: str,
        *,
        limit: int,
        parameters: Mapping[str, str] | None = None,
        query_id: str = "",
        max_execution_time: int = 0,
    ) -> DirectSqlResult:
        """Run *sql* and read at most *limit* rows of its result.

        The engine stops reading at the row and byte limits itself, as SQL may change the
        settings that bound a result.

        Args:
            sql: The statement, sent as it is.
            limit: The most rows to return.
            parameters: Values for the statement's ``{name:Type}`` placeholders.
            query_id: The id ClickHouse logs the statement under.
            max_execution_time: Seconds ClickHouse may run for. 0 sends no limit, for a
                statement that answers at once.

        Returns:
            The rows read, with ``has_more`` set when the statement had more.

        Raises:
            DatabaseError: With ClickHouse's own text, when it stopped the statement.
            RowTooBigError: When the first row is over the byte limit.
            RecursionError: When a value is nested too deeply to read.
            httpx2.TransportError: When ClickHouse can't be reached or stops answering.
        """
        ch = self.settings.clickhouse
        tls = resolve_clickhouse_tls(
            secure=ch.secure,
            ca_cert=ch.ca_cert,
            host=ch.host,
            outbound=self.settings.outbound_tls("clickhouse"),
        )
        params: dict[str, Any] = {
            "database": ch.effective_data_database,
            "quota_key": self.quota_key,
            "max_result_rows": limit + 1,
            "result_overflow_mode": "break",
            # A FORMAT clause after the SQL would end a statement that stops short.
            "output_format": _FORMAT,
            "cancel_http_readonly_queries_on_client_close": 1,
            # A late error must not read as a row.
            "http_write_exception_in_output_format": 0,
            "output_format_json_validate_utf8": 1,
            # A Decimal holds more digits than a JSON number keeps.
            "output_format_json_quote_decimals": 1,
            **merge_log_comment(None),
        }
        if query_id:
            params["query_id"] = query_id
        if max_execution_time:
            params["max_execution_time"] = max_execution_time
        params |= {f"param_{name}": value for name, value in (parameters or {}).items()}

        scheme = "https" if tls.secure else "http"
        seconds = ch.interactive_budget_seconds + max_execution_time + _GRACE_SECONDS
        max_bytes = self.settings.query_views.direct_sql.max_result_bytes
        try:
            async with (
                asyncio.timeout(seconds),
                httpx2.AsyncClient(
                    timeout=httpx2.Timeout(None, connect=ch.interactive_budget_seconds),
                    verify=tls.context or True,
                    trust_env=False,
                ) as client,
                client.stream(
                    "POST",
                    f"{scheme}://{ch.host}:{ch.port}/",
                    params=params,
                    content=sql.encode(),
                    headers={
                        "X-ClickHouse-User": self.username,
                        "X-ClickHouse-Key": self.password,
                        # The byte limit counts what arrives, so nothing may arrive compressed.
                        "Accept-Encoding": "identity",
                    },
                ) as answer,
            ):
                failed = answer.status_code != httpx2.codes.OK
                # SQL can set the response's Content-Encoding header, so nothing decodes by it.
                body, hung_up = await _collect(
                    answer.aiter_raw(),
                    max_bytes=_ERROR_BYTES if failed else max_bytes,
                    max_lines=_ERROR_BYTES if failed else limit + _HEADER_LINES,
                )
        except TimeoutError as exc:
            raise httpx2.ReadTimeout("ClickHouse was still answering at the time limit") from exc
        if failed:
            raise _database_error(body.decode("utf-8", "replace"))
        return await run_blocking(
            lambda: _read_rows(body, hung_up, limit=limit, max_bytes=max_bytes)
        )


def _database_error(text: str) -> DatabaseError:
    late = _LATE_ERROR.fullmatch(text)
    text = late["text"] if late else text
    return DatabaseError(text, name=error_name(text))


def reason_without_sql(exc: DatabaseError) -> str:
    """ClickHouse's reason for *exc*, cut where the error starts to quote the statement."""
    return _QUOTES_THE_SQL.split(str(exc), maxsplit=1)[0]


async def _collect(
    chunks: AsyncIterator[bytes], *, max_bytes: int, max_lines: int
) -> tuple[bytearray, httpx2.RemoteProtocolError | None]:
    """Gather *chunks* until one limit is passed, and the error where ClickHouse hung up.

    Only lines that open a row count, and none once an error follows them.
    """
    body = bytearray()
    opened = 1
    try:
        async for chunk in chunks:
            seen = max(len(body) - 1, 0)
            body += chunk
            opened += body.count(b"\n[", seen)
            full = opened > max_lines and _ERROR_MARK not in body
            if full or len(body) > max_bytes:
                break
    except httpx2.RemoteProtocolError as exc:
        return body, exc
    return body, None


def _read_rows(
    body: bytearray, hung_up: httpx2.RemoteProtocolError | None, *, limit: int, max_bytes: int
) -> DirectSqlResult:
    """Read names, types and rows, one JSON array a line, stopping at the first limit met."""
    lines: list[list[Any]] = []
    start = 0
    has_more = False
    while start < len(body):
        end = body.find(b"\n", start)
        last = end if end >= 0 else len(body) - 1
        over_rows = len(lines) == limit + _HEADER_LINES and body.startswith(b"[", start)
        has_more = over_rows or last >= max_bytes
        row = None if has_more or end < 0 else _row(body[start:end])
        if row is None:
            break
        lines.append(row)
        start = end + 1

    if not has_more:
        # A statement that fails part way through ends its rows with the error, which can
        # cut a row short.
        marked = body.find(_ERROR_MARK, max(start - 1, 0))
        if marked >= 0:
            error = bytes(body[marked : marked + _ERROR_BYTES])
            raise _database_error(error.decode("utf-8", "replace"))
        if hung_up is not None:
            raise hung_up
        if start < len(body):
            raise DatabaseError("ClickHouse answered with something other than rows")
    columns = [str(name) for name in lines[0]] if lines else []
    rows = lines[_HEADER_LINES:]
    if has_more and not rows:
        raise RowTooBigError
    return DirectSqlResult(
        rows=[dict(zip(columns, row, strict=True)) for row in rows],
        columns=columns,
        has_more=has_more,
    )


def _row(line: bytearray) -> list[Any] | None:
    """The JSON array on *line*, or None where the line is no row."""
    try:
        row = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return None
    return row if isinstance(row, list) else None


def error_name(text: str) -> str | None:
    """ClickHouse's name for the error *text* reports, such as ``SYNTAX_ERROR``."""
    match = _ERROR_NAME.search(text)
    return match.group(1) if match else None


def syntax_error_position(text: str, sql: str) -> int | None:
    """Where in *sql* ClickHouse stopped parsing, in characters from 1.

    A function that parses SQL raises the same error on a value it reads, so a position
    counts only where *sql* itself holds the token the error names.

    Args:
        text: ClickHouse's error.
        sql: The caller's statement.

    Returns:
        The position, or None where the error is not shown to be about *sql*.
    """
    match = _SYNTAX_PLACE.search(text)
    if match is None:
        return None
    sent = sql.encode()
    at, token = int(match.group(1)) - 1, match.group(2).encode()
    stops_short = token == b"end of query" and not sent[at:].strip(b"; \t\r\n")
    if not stops_short and (not token or not sent[at:].startswith(token)):
        return None
    return len(sent[:at].decode("utf-8", "ignore")) + 1
