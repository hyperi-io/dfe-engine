#  Project:      dfe-engine
#  File:         clickhouse_manager.py
#  Purpose:      ClickHouse connection management using clickhouse-connect
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2025 HYPERI PTY LIMITED

"""ClickHouse connection management using clickhouse-connect.

Uses the official ClickHouse Inc. driver with built-in HTTP connection pooling.

Every data-plane op runs through scalo's
:class:`~scalo.resilience.ReconnectingResilience`, which the manager binds to
ClickHouse: a CONNECTION outage (transport error or a CH connection code) backs
off AND rebuilds the pooled client between attempts. A RATE_LIMITED (202) error
backs off WITHOUT reconnecting (the connection is fine, the server is busy). A
real query error (syntax / memory / access / exec-timeout) surfaces
immediately un-retried. When ``clickhouse.cloud.autowake`` is on, a connection
outage additionally fires the CH Cloud resume hook (START a stopped/idle
service) and extends the budget to the cold-start window. The CH error
classifiers live in :mod:`dfe_engine.clickhouse.errors`; the generic engine lives
in scalo (promoted from dfe in scalo 2.29.6). Budget exhaustion raises scalo's
:class:`~scalo.resilience.ServiceUnavailable`, which the API maps to 503.
"""

import logging
import math
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import chain
from threading import Event, Lock, Thread, local
from typing import TYPE_CHECKING, Any, TypeVar

import clickhouse_connect
from clickhouse_connect.driver import Client
from scalo.logger import logger
from scalo.metrics.db import track_db_query
from scalo.resilience import ReconnectingResilience, ResilienceConfig, ServiceUnavailable

from ..settings import get_settings
from .attribution import merge_log_comment
from .client_settings import JSON_DATES_AS_TEXT
from .errors import classify, is_connection_error, is_retryable_error, parse_code
from .statements import split_statements
from .tls import release_pool, resolve_clickhouse_tls

if TYPE_CHECKING:
    from scalo.metrics import MetricsManager

    from ..settings import DFESettings

T = TypeVar("T")

# Set while a request a person waits on is served, so its ops give up sooner.
_READ_BUDGET: ContextVar[float | None] = ContextVar("clickhouse_read_budget", default=None)
# Set by the request's first op to run out of budget, so its later ones don't wait too.
_READ_GAVE_UP: ContextVar[Event | None] = ContextVar("clickhouse_read_gave_up", default=None)


@contextmanager
def console_read(budget_seconds: float) -> Generator[None]:
    """Give up on a server that cannot be reached after *budget_seconds*, for the block.

    Unreachable means the TCP connect or TLS handshake does not finish. A server that
    takes a connection and never answers runs to the driver's read timeout, as a slow
    query does. A rate limit keeps the data-plane back-off, and with CH Cloud
    auto-wake on, the wake is started and not waited for.
    """
    token = _READ_BUDGET.set(budget_seconds)
    gave_up = _READ_GAVE_UP.set(Event())
    try:
        yield
    finally:
        _READ_GAVE_UP.reset(gave_up)
        _READ_BUDGET.reset(token)


class SharedAttempt:
    """One attempt at a time, where a caller that waited takes the failure it waited on."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._error: Exception | None = None
        self._failures = 0

    def run[R](self, attempt: Callable[[], R], *, wait_seconds: float | None) -> R:
        """Run *attempt* once no other is in flight.

        Args:
            attempt: What to run. It returns at once where an earlier one did the work.
            wait_seconds: The longest to wait for the one in flight. None waits it out.

        Raises:
            ServiceUnavailable: The attempt in flight outlasted *wait_seconds*.
        """
        seen = self._failures
        if not self._lock.acquire(timeout=-1 if wait_seconds is None else wait_seconds):
            raise ServiceUnavailable("ClickHouse could not be reached")
        try:
            if self._failures != seen and self._error is not None:
                raise self._error.with_traceback(None)
            try:
                return attempt()
            except Exception as exc:
                self._error = exc
                self._failures += 1
                raise
        finally:
            self._lock.release()


def _why(exc: Exception) -> tuple[Any, ...]:
    """Return what tells one cause of a failed connect from another.

    The driver raises one type for a refused port, a failed DNS lookup and a failed TLS
    handshake, so the urllib3 error beneath it is part of the answer.
    """
    beneath = getattr(exc.__cause__, "reason", None) or exc.__cause__
    return classify(exc), parse_code(exc), type(exc), type(beneath)


def _not_one_failed_try(record: logging.LogRecord) -> bool:
    """Drop the lines urllib3 and the driver write for each try, which raises as well."""
    if record.msg == "Unexpected Http Driver Exception":
        return False
    if not str(record.msg).startswith("Retrying ("):
        return True
    # Only ClickHouse's URLs have a query_id or are /ping, so urllib3's other callers keep theirs.
    url = str(record.args[-1]) if isinstance(record.args, tuple) and record.args else ""
    return "query_id=" not in url and not url.endswith("/ping")


for _library in ("clickhouse_connect.driver._backend.http_sync", "urllib3.connectionpool"):
    logging.getLogger(_library).addFilter(_not_one_failed_try)


class ClickHouseClientWrapper:
    """Wrapper around clickhouse-connect Client to provide backward-compatible execute() method.

    clickhouse-connect uses:
    - command() for DDL/DML statements (CREATE, DROP, ALTER, INSERT without data)
    - query() for SELECT statements that return data

    This wrapper provides execute() that auto-routes to the appropriate method, and
    passes query()/command()/insert() straight through, so a caller written against
    clickhouse-connect (the hunt coordinator) works on it unchanged.

    Every op runs through the manager's resilience layer
    (:meth:`ClickHouseManager.run_resilient`), so a transient CH outage reconnects
    and recovers transparently. The ``_client`` property always resolves the LIVE
    pooled client, so an op re-run after a reconnect uses the rebuilt one and
    external admin paths (RBAC reconcile, the sampler unwrap) that reach for the
    raw driver client still work.
    """

    def __init__(
        self,
        manager: ClickHouseManager,
        *,
        run: Callable[[Callable[[], Any]], Any] | None = None,
    ):
        self._manager = manager
        # The resilience every op runs through. The manager's own unless a bounded one is given.
        self._run_resilient = run or manager.run_resilient

    def _run[T](self, operation: str, op: Callable[[], T]) -> T:
        """Run *op* through the resilience, timing each attempt under *operation*.

        A failed attempt counts as an error even where a retry then works.
        """
        metrics = self._manager.metrics
        if metrics is not None:
            op = track_db_query(metrics, "clickhouse", operation)(op)
        return self._run_resilient(op)

    def __enter__(self) -> ClickHouseClientWrapper:
        # The ClickHouseManager singleton owns the underlying client's lifecycle.
        # `with get_clickhouse_client() as ch` is scoping sugar only, so __exit__
        # must NOT close the shared client out from under other callers.
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    @property
    def _client(self) -> Client:
        """The LIVE clickhouse-connect client, built lazily and rebuilt after a reconnect.

        A property, not a stored reference, so (a) an op re-run inside the
        resilience loop after ``reconnect`` picks up the freshly rebuilt pooled
        client, and (b) the admin paths that reach for the raw driver client
        (``.get_clickhouse_client()._client`` for the RBAC reconcile. The sampler's
        ``_raw_client`` unwrap) keep resolving.
        """
        return self._manager._live_client()

    def query(self, query: str, *args, **kwargs):
        """Raw SELECT -> the clickhouse-connect QueryResult.

        Use it when the caller needs the result object (``.column_names`` and
        ``.result_rows``). ``execute()`` yields only result_rows and ``query_rows()``
        returns ``(columns, rows)``.
        """
        kwargs["settings"] = merge_log_comment(kwargs.get("settings"))
        return self._run("query", lambda: self._client.query(query, *args, **kwargs))

    def query_row_block_stream(self, query: str, *args, **kwargs):
        """Stream a SELECT's rows in blocks, so the caller can stop reading part way.

        Only the opening is retried: a retry after blocks were consumed would repeat
        their rows.
        """
        kwargs["settings"] = merge_log_comment(kwargs.get("settings"))
        return self._run(
            "query_stream", lambda: self._client.query_row_block_stream(query, *args, **kwargs)
        )

    def command(self, statement: str, *args, **kwargs):
        """Raw DDL/DML passthrough to clickhouse-connect's ``command()``."""
        kwargs["settings"] = merge_log_comment(kwargs.get("settings"))
        return self._run("command", lambda: self._client.command(statement, *args, **kwargs))

    def insert(self, table: str, *args, **kwargs):
        """Row insert through the resilience layer, to clickhouse-connect's ``insert``.

        The call is ``insert(table, rows, column_names=, database=)``. A retry can insert the same row twice, which is safe only where the table
        collapses duplicates. Every hunt coordination table this is used for is
        ReplacingMergeTree.
        """
        kwargs["settings"] = merge_log_comment(kwargs.get("settings"))
        return self._run("insert", lambda: self._client.insert(table, *args, **kwargs))

    def query_rows(self, query: str, *args, **kwargs):
        """Run a SELECT and return ``(column_names, result_rows)``.

        ``execute()`` discards column names (it only yields ``result_rows``),
        which is fine for scalar/aggregate reads but loses the shape needed to
        assemble row dicts. Use this when the caller needs to map values back to
        their columns (e.g. sampling whole rows).
        """
        kwargs["settings"] = merge_log_comment(kwargs.get("settings"))

        def op():
            result = self._client.query(query, *args, **kwargs)
            return list(result.column_names), result.result_rows

        return self._run("query", op)

    def execute(self, query: str, *args, **kwargs):
        """Execute a query, routing to command() or query() based on query type.

        For backward compatibility with clickhouse-driver style code. A script of
        several statements runs one statement at a time, cut where a semicolon ends
        a statement (:func:`~dfe_engine.clickhouse.statements.split_statements`),
        so a ``;`` inside a string, a quoted identifier or a comment never splits
        one in two. Each statement is its own resilient unit, so a reconnect
        mid-script re-runs only the failing one, never those already applied.

        A single statement returns what its route returns. Several return the rows
        of those that return rows, in order.
        """
        statements = split_statements(query) or [query.strip()]
        results = [self._execute_single(stmt, *args, **kwargs) for stmt in statements]
        if len(results) == 1:
            return results[0]
        return list(chain.from_iterable(rows for rows in results if isinstance(rows, list)))

    def _execute_single(self, query: str, *args, **kwargs):
        """Execute a single query statement through the resilience layer."""
        query_upper = query.strip().upper()
        # Attribution: stamp the log_comment tag here too - the DESCRIBE/DDL/SELECT
        # sub-paths below call self._client directly, bypassing the query/command/
        # query_rows wrapper hooks, so execute()'d DDL would otherwise be unattributed.
        kwargs["settings"] = merge_log_comment(kwargs.get("settings"))

        # DESCRIBE, DESC, EXISTS, EXPLAIN, SHOW return data - use query()
        if query_upper.startswith(("DESCRIBE", "DESC", "EXISTS", "EXPLAIN", "SHOW")):
            return self._run(
                "query", lambda: self._client.query(query, *args, **kwargs).result_rows
            )

        # INSERT with data - use insert() method
        # clickhouse-driver style: execute("INSERT INTO table (cols) VALUES", [(data, ...)])
        if query_upper.startswith("INSERT") and args and isinstance(args[0], (list, tuple)):
            data = args[0]
            return self._run("insert", lambda: self._handle_insert_with_data(query, data))

        # DDL/DML commands that don't return data go to command()
        if query_upper.startswith(
            (
                "CREATE",
                "DROP",
                "ALTER",
                "TRUNCATE",
                "RENAME",
                "INSERT",
                "DELETE",
                "UPDATE",
                "SET",
                "USE",
                "GRANT",
                "REVOKE",
                "ATTACH",
                "DETACH",
                "OPTIMIZE",
                "EXCHANGE",
                "SYSTEM",
                "CHECK",
                "KILL",
            )
        ):
            return self._run("command", lambda: self._client.command(query, *args, **kwargs))

        # SELECT queries return data
        return self._run("query", lambda: self._client.query(query, *args, **kwargs).result_rows)

    def _handle_insert_with_data(self, query: str, data: list):
        """Handle INSERT statements with data using clickhouse-connect's insert() method.

        Converts clickhouse-driver style INSERT calls to clickhouse-connect format.
        """
        import re

        # Parse INSERT INTO table (columns) VALUES
        # Pattern: INSERT INTO [db.]table (col1, col2, ...) VALUES
        pattern = r"INSERT\s+INTO\s+([^\s(]+)\s*\(\s*([^)]+)\s*\)\s*VALUES"
        match = re.search(pattern, query, re.IGNORECASE)

        if not match:
            # Fallback: try to execute as raw query (may fail)
            raise ValueError(f"Cannot parse INSERT query for data insertion: {query[:100]}...")

        table_name = match.group(1)
        columns_str = match.group(2)
        column_names = [c.strip() for c in columns_str.split(",")]

        # Use clickhouse-connect's insert() method
        return self._client.insert(table_name, data, column_names=column_names)


class ClickHouseManager:
    """Manages ClickHouse connections using clickhouse-connect.

    Uses built-in HTTP connection pooling via urllib3.
    Pool configuration is managed via settings.clickhouse.connections_max.

    Owns the scalo :class:`~scalo.resilience.ReconnectingResilience` that every
    data-plane op runs through (see :meth:`run_resilient`): it injects the CH
    error classifiers, the reconnect (rebuild the pooled client) and - when
    ``clickhouse.cloud.autowake`` is on - the CH Cloud resume hook.
    """

    _instance = None  # Singleton instance

    def __init__(
        self,
        target_config_data: dict | None = None,
        *,
        settings: DFESettings | None = None,
        sleep: Callable[[float], None] | None = None,
        now: Callable[[], float] | None = None,
        cloud_service: Any | None = None,
        connect_timeout: float | None = None,
        database: str | None = None,
    ):
        self.lock = Lock()
        self._connecting = SharedAttempt()
        # Seconds the last failed connect took, 0 once one works.
        self._failed_after = 0.0
        # None leaves the user's default database, which a bootstrap client needs.
        self._database = database
        # None leaves the driver's own.
        self._connect_timeout = connect_timeout
        # Held while a Cloud wake is in flight.
        self._wake_lock = Lock()
        # A console read connects through a manager of its own, one per budget.
        self._readers: dict[float, ClickHouseManager] = {}
        self._console: dict[float, ReconnectingResilience] = {}
        self.target_config_data = target_config_data or {}
        self._settings = settings or get_settings()
        self.connections_max = self._settings.clickhouse.connections_max
        self._client: Client | None = None
        self._pool_manager = None
        # The causes this outage has logged, so each is one error. A connect that works
        # starts a new set, so a slower thread's failure is not held against the next outage.
        self._connect_failures: set[tuple[Any, ...]] = set()
        # Reconnect-and-retry engine (scalo), built lazily on first op so the
        # classifiers + config are read once the settings are in place.
        self._resilience: ReconnectingResilience | None = None
        # One per budget, so the requests waiting on a down server share its outage.
        self._bounded: dict[float, ReconnectingResilience] = {}
        self._resilience_lock = Lock()
        # The client each thread's last call ran on, which is all its reconnect may tear down.
        self._used = local()
        # Injectable clock -> the resilience layer (tests pass fakes so they never
        # really sleep and never race a real clock).
        self._sleep = sleep
        self._now = now
        # Injectable CH Cloud lifecycle hook for the autowake resume hook. Tests
        # inject a DOUBLE so no paid Cloud instance is ever touched. Production
        # builds one from the clickhouse.cloud control-plane settings.
        self._cloud_service = cloud_service
        # The process's metrics manager, which the API's startup sets. None records nothing.
        self.metrics: MetricsManager | None = None

    @classmethod
    def get_instance(cls, target_config_data: dict | None = None):
        """The process-wide manager, built on the first call."""
        if cls._instance is None:
            cls._instance = cls(target_config_data)
        return cls._instance

    @classmethod
    def reset_instance(cls):
        """Reset the singleton instance (useful for testing)."""
        if cls._instance is not None:
            cls._instance.close()
            cls._instance = None

    def close(self) -> None:
        """Close this manager's pooled client and pool. The next op builds a fresh one."""
        for reader in list(self._readers.values()):
            reader._cleanup()
        self._cleanup()

    def get_clickhouse_client(self) -> ClickHouseClientWrapper:
        """Get a ClickHouse client wrapper with connection pooling + resilience.

        Returns a wrapper whose ops run through the resilience layer. The client
        itself is built lazily on first use (so an INITIAL connect to a stopped CH
        Cloud service is covered by the same reconnect/auto-wake path as a
        mid-session drop). Returns a wrapper that provides the backward-compatible
        execute() method.
        """
        return ClickHouseClientWrapper(self)

    def get_bounded_client(self, budget_seconds: float) -> ClickHouseClientWrapper:
        """A client whose ops give up on a down server after *budget_seconds*.

        The same pooled client, classifiers and reconnect as
        :meth:`get_clickhouse_client`, with a budget of its own and no CH Cloud
        auto-wake: for a read a console request waits on, which should answer
        :class:`~scalo.resilience.ServiceUnavailable` (503) in seconds rather than
        sit out the data-plane budget or wake a paused service. An attempt already
        in flight still runs to the driver's own timeout.
        """
        with self._resilience_lock:
            bounded = self._bounded.get(budget_seconds)
            if bounded is None:
                config = self._budgeted_config(budget_seconds)
                bounded = self._bounded[budget_seconds] = self._build_resilience(config)
        return ClickHouseClientWrapper(self, run=bounded.run)

    def _budgeted_config(self, budget_seconds: float) -> ResilienceConfig:
        """``clickhouse.resilience`` with *budget_seconds* as both of its budgets."""
        unbudgeted = self._settings.clickhouse.resilience.model_dump(
            exclude={"budget_seconds", "waking_budget_seconds"}
        )
        return ResilienceConfig(
            **unbudgeted,
            budget_seconds=budget_seconds,
            waking_budget_seconds=budget_seconds,
        )

    def _console_resilience(self, budget_seconds: float) -> ReconnectingResilience:
        """Retry a server that cannot be reached, for *budget_seconds* and no longer."""
        with self._resilience_lock:
            console = self._console.get(budget_seconds)
            if console is None:
                autowake = self._settings.clickhouse.cloud.autowake
                console = self._console[budget_seconds] = self._build_resilience(
                    self._budgeted_config(budget_seconds),
                    on_connect_failure=self._wake_without_waiting if autowake else None,
                    is_transient=is_connection_error,
                )
        return console

    def _reader(self, budget_seconds: float) -> ClickHouseManager:
        """The manager whose connects are held to *budget_seconds*."""
        with self._resilience_lock:
            reader = self._readers.get(budget_seconds)
            if reader is None:
                reader = self._readers[budget_seconds] = ClickHouseManager(
                    self.target_config_data,
                    settings=self._settings,
                    connect_timeout=budget_seconds,
                    database=self._database,
                    now=self._now,
                )
        return reader

    def run_resilient(self, op: Callable[[], T]) -> T:
        """Run *op* through the reconnect-and-retry engine.

        A transient CH outage backs off and recovers on the next success (a
        connection outage also rebuilds the pooled client + may auto-wake). A
        real query error surfaces immediately. Budget exhaustion raises
        :class:`~scalo.resilience.ServiceUnavailable` (API -> 503). Inside
        :func:`console_read` an outage has the shorter budget.
        """
        budget = _READ_BUDGET.get()
        if budget is None:
            return self._get_resilience().run(op)
        gave_up = _READ_GAVE_UP.get()
        if gave_up is not None and gave_up.is_set():
            raise ServiceUnavailable("ClickHouse could not be reached")
        try:
            return self._console_resilience(budget).run(self._in_time(op, budget))
        except ServiceUnavailable:
            if gave_up is not None:
                gave_up.set()
            raise
        except Exception as exc:
            if is_connection_error(exc) or not is_retryable_error(exc):
                raise
            if not self._settings.clickhouse.resilience.enabled:
                raise
            # The server answered, so it is busy rather than gone.
            return self._get_resilience().run(op)

    def _clock(self) -> float:
        return (self._now or time.monotonic)()

    def _in_time(self, op: Callable[[], T], budget: float) -> Callable[[], T]:
        """*op*, giving up once another connect as slow as the last would overrun *budget*."""
        reader = self._reader(budget) if self._connect_timeout is None else self
        deadline = self._clock() + budget

        def attempt() -> T:
            try:
                return op()
            except Exception as exc:
                if not is_connection_error(exc):
                    raise
                if self._clock() + reader._failed_after < deadline:
                    raise
                if self._settings.clickhouse.cloud.autowake:
                    self._wake_without_waiting()
                raise ServiceUnavailable("ClickHouse could not be reached") from exc

        return attempt

    def ping(self) -> bool:
        """Fast readiness probe: is ClickHouse reachable right now?

        A SINGLE bounded check (clickhouse-connect's ``/ping``, hard 3s
        timeout) that DELIBERATELY bypasses :meth:`run_resilient`. A readiness
        poll must fail fast and must NOT sit inside the reconnect/auto-wake
        budget: that budget is for real operations, a paused CH Cloud has to
        read as NOT ready, and a kubelet poll must never trigger a (billable)
        auto-wake. Never raises - any failure (unreachable, build error) reads
        as not-ready.
        """
        try:
            return bool(self._live_client().ping())
        except Exception:
            return False

    def _live_client(self) -> Client:
        """Return the live pooled client, building it if absent (or after a reconnect)."""
        budget = _READ_BUDGET.get()
        if budget is not None and self._connect_timeout is None:
            return self._reader(budget)._live_client()
        # A build that fails leaves this thread with no client to tear down.
        self._used.client = None
        if self._client is None:
            self._initialize_client()
        client = self._client
        if client is None:  # _initialize_client sets it or raises
            raise RuntimeError("ClickHouse client failed to initialise")
        self._used.client = client
        return client

    def _reconnect(self) -> None:
        """Resilience reconnect hook that tears the pooled client down.

        The next op rebuilds a fresh one against the recovered (or newly-woken) server.
        A client built since this thread's call failed stays: each budget has its own
        resilience over the one pool, and another's reconnect has already replaced it.
        """
        budget = _READ_BUDGET.get()
        if budget is not None and self._connect_timeout is None:
            self._reader(budget)._reconnect()
            return
        with self.lock:
            # A failed build left no client, and released its own pool.
            if self._client is not None and self._client is getattr(self._used, "client", None):
                self._cleanup()

    def _get_resilience(self) -> ReconnectingResilience:
        """Build (once) the CH-bound reconnect-and-retry engine from settings.

        Injects the CH error classifiers (connection vs rate-limit vs real
        query error), the reconnect, and - only when ``clickhouse.cloud.autowake``
        is on - the Cloud resume hook. Config is the ``clickhouse.resilience``
        block (config-cascade), passed straight into scalo's ``ResilienceConfig``.
        """
        with self._resilience_lock:
            if self._resilience is None:
                ch = self._settings.clickhouse
                self._resilience = self._build_resilience(
                    ResilienceConfig(**ch.resilience.model_dump()),
                    on_connect_failure=self._autowake_resume if ch.cloud.autowake else None,
                )
        return self._resilience

    def _build_resilience(
        self,
        config: ResilienceConfig,
        *,
        on_connect_failure: Callable[[], bool] | None = None,
        is_transient: Callable[[Exception], bool] = is_retryable_error,
    ) -> ReconnectingResilience:
        """A resilience layer over this manager's pooled client, on the injected clock."""
        clock: dict[str, Any] = {}
        if self._sleep is not None:
            clock["sleep"] = self._sleep
        if self._now is not None:
            clock["now"] = self._now
        return ReconnectingResilience(
            config,
            name="ClickHouse",
            is_transient=is_transient,
            is_reconnectable=is_connection_error,
            reconnect=self._reconnect,
            on_connect_failure=on_connect_failure,
            unavailable_exc=ServiceUnavailable,
            **clock,
        )

    def _autowake_resume(self) -> bool:
        """on_connect_failure hook (wired ONLY when clickhouse.cloud.autowake is on).

        A CH connection outage may be a stopped/idle CH Cloud service, so START it
        (billable) and report a wake so the resilience budget extends to the
        cold-start window. The reconnect loop then recovers the INSTANT the woken
        service accepts connections. Returns False (a plain transient outage) when
        the service is already running/starting or the wake could not be initiated
        - never lets a lifecycle error escape into the retry loop.
        """
        try:
            service = self._cloud_service_for_autowake()
            status = service.status()
            if status.is_running or status.state == "starting":
                return False
            service.start()  # idempotent + billable
            logger.info("CH Cloud autowake: resume issued, extending resilience budget")
            return True
        except Exception as exc:
            logger.warning("CH Cloud autowake resume failed", error=str(exc))
            return False

    def _wake_without_waiting(self) -> bool:
        """Start the Cloud wake on its own thread, leaving the caller's budget as it is.

        One wake is in flight at a time.
        """
        if not self._wake_lock.acquire(blocking=False):
            return False

        def wake() -> None:
            try:
                self._autowake_resume()
            finally:
                self._wake_lock.release()

        Thread(target=wake, name="clickhouse-autowake", daemon=True).start()
        return False

    def _cloud_service_for_autowake(self):
        """The CH Cloud lifecycle driver for the autowake hook.

        Tests inject a double via the constructor's ``cloud_service`` so no paid
        instance is touched. Production builds one from the control-plane settings.
        """
        if self._cloud_service is not None:
            return self._cloud_service
        from .cloud import CloudService

        return CloudService(self._settings.clickhouse.cloud)

    def _log_connecting(self, message: str, **fields: Any) -> None:
        """Log a step of connecting, at debug while connecting keeps failing."""
        level = "DEBUG" if self._connect_failures else "INFO"
        logger.log(level, message, **fields)

    def _is_new_cause(self, exc: Exception, outage: set[tuple[Any, ...]]) -> bool:
        """Record why a connect failed in *outage*, and return True the first time."""
        why = _why(exc)
        with self.lock:
            new = why not in outage
            outage.add(why)
        return new

    def _initialize_client(self):
        """Initialize the ClickHouse client with connection pooling.

        One connect runs at a time and its waiters share a failure, waiting no longer
        than the connect timeout. A caller may retry through a long outage, so each
        cause is logged as an error once an outage, and at debug while it repeats.
        """
        outage = self._connect_failures
        try:
            self._connecting.run(self._build_client, wait_seconds=self._connect_timeout)
        except ServiceUnavailable:
            raise
        except Exception as e:
            if not self._is_new_cause(e, outage):
                logger.debug(f"ClickHouse client still not initialized: {e}")
                raise
            logger.error(f"Failed to initialize ClickHouse client: {e}")
            if self.target_config_data.get("ch_host", "localhost") == "localhost":
                logger.warning(
                    "If using localhost, ensure ClickHouse is running and accessible. "
                    "For local dev without auth, do not set username/password in targets file."
                )
            raise

    def _build_client(self) -> None:
        """Build the client if no one has, noting how long a failed connect took."""
        if self._client is not None:
            return
        started = self._clock()
        try:
            host = self.target_config_data.get("ch_host", "localhost")
            port = self.target_config_data.get("ch_port", 8123)
            user = self.target_config_data.get("ch_username")
            password = self.target_config_data.get("ch_password")
            secure = self.target_config_data.get("ch_secure", True)
            ca_cert = self.target_config_data.get("ch_ca_cert")

            # The one TLS resolver every clickhouse-connect client in the engine
            # goes through: an unreadable ca_cert refuses here rather than
            # silently connecting without a trust anchor.
            tls = resolve_clickhouse_tls(
                secure=secure,
                ca_cert=ca_cert,
                host=host,
                outbound=self._settings.outbound_tls("clickhouse"),
            )

            is_password_set = password is not None

            self._log_connecting(
                "Initializing ClickHouse client",
                user=user,
                host=host,
                port=port,
                secure=secure,
                pw_set=is_password_set,
            )

            # Custom pool manager for connection pooling (clickhouse-connect uses
            # urllib3). The TLS context, and the CA in it, are set HERE so pooled
            # connections carry the posture. They only bite on the HTTPS path.
            # A pool left by a failed attempt goes first.
            if self._pool_manager is not None:
                release_pool(self._pool_manager)
            self._pool_manager = tls.pool_manager(maxsize=self.connections_max, num_pools=10)

            # Build connection parameters. Typed dict[str, Any] because the values
            # are heterogeneous (str/int/PoolManager/bool) and get **-unpacked into
            # clickhouse_connect.get_client's precisely-typed kwargs.
            connect_params: dict[str, Any] = {
                "host": host,
                "port": port,
                "pool_mgr": self._pool_manager,
                # One client serves every worker thread, and the ClickHouse server
                # refuses a second query in flight on one session (SESSION_IS_LOCKED).
                "autogenerate_session_id": False,
                "settings": dict(JSON_DATES_AS_TEXT),
            }

            if self._connect_timeout is not None:
                # The driver takes whole seconds.
                connect_params["connect_timeout"] = max(1, math.ceil(self._connect_timeout))
            if self._database:
                connect_params["database"] = self._database

            # Add authentication if provided
            if user is not None:
                connect_params["username"] = user
            if password is not None:
                connect_params["password"] = password

            # Configure HTTPS. The context is NOT repeated here -- it is already baked
            # into pool_mgr above, and clickhouse-connect ignores a ca_cert kwarg
            # once a pool_mgr is supplied.
            if tls.secure:
                connect_params["secure"] = True
                connect_params["verify"] = True

            # Log connection params (without password)
            log_params = {k: v for k, v in connect_params.items() if k != "password"}
            log_params.pop("pool_mgr", None)  # Don't log pool manager object
            self._log_connecting(f"Creating clickhouse-connect client with: {log_params}")

            client = clickhouse_connect.get_client(**connect_params)
            with self.lock:
                self._client = client
                self._connect_failures = set()

            logger.info("ClickHouse client initialized successfully")

        except Exception:
            # clickhouse-connect keeps every pool it is handed until it is released.
            if self._pool_manager is not None:
                release_pool(self._pool_manager)
                self._pool_manager = None
            self._failed_after = self._clock() - started
            raise
        self._failed_after = 0.0

    def _cleanup(self):
        """Clean up the ClickHouse client and pool."""
        try:
            if self._client is not None:
                self._client.close()
                self._client = None
                self._log_connecting("ClickHouse client closed successfully.")
            if self._pool_manager is not None:
                release_pool(self._pool_manager)
                self._pool_manager = None
                self._log_connecting("ClickHouse connection pool cleared successfully.")
        except Exception as e:
            logger.error(f"Failed to cleanup ClickHouse client: {e}")
