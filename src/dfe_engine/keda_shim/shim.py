#  Project:      dfe-engine
#  File:         keda_shim/shim.py
#  Purpose:      Config-driven ClickHouse-query -> KEDA metrics-api adapter (fail-safe)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The QueryShim - runs a config-defined ClickHouse query, returns one integer.

KEDA's ``metrics-api`` scaler polls the shim. The shim runs the SQL named in its
config catalogue and hands back a single number. The reason for a shim (rather than
KEDA talking to ClickHouse directly) is the FAIL-SAFE: a wrong or unreachable metric
must never run replicas UP and blow the cloud bill. So every query caches its
last-good value and, on ANY failure, returns that cache -> KEDA sees no change ->
scaling FREEZES at current. A cold start with no cache falls back to the query's
``cold_hold`` (0 = hold at min), so a broken metric can only ever hold or scale
DOWN, never up.

Queries live in config (``queries.yaml`` + an optional mounted override), not code,
so a HyperDX schema rename or a new scaling signal is a config edit, not a rebuild.
"""

import contextlib
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import clickhouse_connect
from scalo.logger import logger

from dfe_engine import scaling_pressure
from dfe_engine.clickhouse.errors import is_connection_error
from dfe_engine.clickhouse.tls import resolve_clickhouse_tls
from dfe_engine.settings import DFESettings
from dfe_engine.yaml_utils import deep_merge, yaml_load

_BUILTIN_QUERIES = Path(__file__).parent / "queries.yaml"
# Database and request-param values land in SQL IDENTIFIER position (a db name) or a
# bind slot, never as free HTML/text - so allow a safe identifier charset and reject
# anything else BEFORE it reaches ClickHouse. Belt to the CH bind braces. ``\Z``, not ``$``:
# ``$`` also matches before a trailing newline.
_IDENT = re.compile(r"^[A-Za-z0-9_-]+\Z")


def _ch_client(
    settings: DFESettings, *, connect: Callable[..., Any] = clickhouse_connect.get_client
) -> Any:
    """A raw clickhouse-connect client from the engine's CH settings.

    Raw (not the ClickHouseManager resilience wrapper): the shim is a tiny read-only
    poller, so it wants the plain client, not the autowake/pool machinery. Same
    host/port/username/password/secure/verify/ca_cert the hunt-runner and the
    integration ``ch_client`` fixture build from.

    No session: FastAPI runs each poll on its own worker thread, and
    clickhouse-connect refuses a second query in flight on one session.

    Args:
        settings: The engine settings whose ``clickhouse`` section is used.
        connect: Builds the client from keyword arguments.

    Returns:
        The client ``connect`` built.
    """
    ch = settings.clickhouse
    tls = resolve_clickhouse_tls(
        secure=ch.secure,
        ca_cert=ch.ca_cert,
        host=ch.host,
        outbound=settings.outbound_tls("clickhouse"),
    )
    return connect(
        host=ch.host,
        port=ch.port,
        username=ch.username,
        password=ch.password,
        autogenerate_session_id=False,
        **tls.connect_kwargs(),
    )


class QueryShim:
    """Runs named, config-defined ClickHouse queries with a last-good fail-safe."""

    def __init__(
        self,
        settings: DFESettings,
        *,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._client_factory = client_factory or (lambda: _ch_client(settings))
        self._client: Any = None
        # Polls arrive on concurrent worker threads. The lock guards which client is current.
        self._client_lock = threading.Lock()
        self._cache: dict[str, int] = {}
        self._queries = self._load_queries()

    def _load_queries(self) -> dict[str, dict]:
        catalogue = yaml_load(_BUILTIN_QUERIES) or {}
        override = self._settings.keda_shim.query_config
        if override and Path(override).exists():
            catalogue = deep_merge(catalogue, yaml_load(Path(override)) or {})
        return catalogue.get("queries", {})

    @property
    def query_names(self) -> list[str]:
        """The query names this shim can answer (built-ins + any config override)."""
        return sorted(self._queries)

    def _client_get(self) -> Any:
        """Return the shared client, building one when there is none.

        The build runs outside the lock, so a ClickHouse that is slow to connect
        cannot queue every poll behind it. A poll that loses the race to install its
        client closes it and uses the winner's.
        """
        with self._client_lock:
            if self._client is not None:
                return self._client
        built = self._client_factory()
        with self._client_lock:
            if self._client is None:
                self._client = built
                return built
            current = self._client
        self._close(built)
        return current

    def _client_drop(self, client: Any) -> None:
        """Close a client whose connection failed, so the next poll builds a fresh one.

        Only a connection error calls this. A query error leaves the link sound, and
        every build costs three round trips to ClickHouse.
        """
        with self._client_lock:
            if self._client is client:
                self._client = None
        self._close(client)

    @staticmethod
    def _close(client: Any) -> None:
        """Close a client the shim no longer holds.

        clickhouse-connect registers a TLS client's connection pool in a process-wide
        table that only ``close()`` removes it from, so a client dropped unclosed
        holds its pool and socket for the life of the process.
        """
        # A failed close must not turn the held value into an error KEDA sees.
        with contextlib.suppress(Exception):
            client.close()

    def _db(self, token: str) -> str:
        """Resolve a query's ``database`` token to a validated CH identifier.

        ``otel`` and ``data`` both resolve to the one DFE database -- the tokens
        survive because the query catalogue names them, not because the tables
        live apart. A literal passes through for a query pointed elsewhere.
        """
        dfe = self._settings.clickhouse.effective_data_database
        resolved = {"otel": dfe, "data": dfe}.get(token, token)
        if not _IDENT.match(resolved):
            raise ValueError(f"unsafe database identifier: {resolved!r}")
        return resolved

    def _build(self, cfg: dict, params: dict[str, str]) -> tuple[str, dict[str, Any]]:
        """Return ``(sql, ch_bind_parameters)`` for a query config + request params."""
        db = self._db(str(cfg.get("database", "data")))
        if cfg.get("builtin") == "hunt_backlog":
            # ONE SQL source of truth for the due-count (no drift vs a copied string).
            from dfe_engine.hunts.schedule import due_query

            return due_query(db), {}
        sql = scaling_pressure.apply(str(cfg["sql"]).replace("__DB__", db))
        ch_params: dict[str, Any] = dict(cfg.get("binds", {}))
        for name in cfg.get("params", []):
            value = params.get(name)
            if value is None:
                raise ValueError(f"missing required query param: {name}")
            if not _IDENT.match(value):
                raise ValueError(f"unsafe query param {name}={value!r}")
            ch_params[name] = value
        return sql, ch_params

    @staticmethod
    def _clamp(value: int, cfg: dict) -> int:
        lo, hi = cfg.get("clamp_min"), cfg.get("clamp_max")
        if lo is not None:
            value = max(int(lo), value)
        if hi is not None:
            value = min(int(hi), value)
        return value

    @staticmethod
    def _cache_key(name: str, params: dict[str, str]) -> str:
        return name + "|" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))

    def run(self, name: str, params: dict[str, str] | None = None) -> int:
        """Run query ``name`` and return one integer - NEVER raises to the caller.

        Unknown ``name`` is a config error (raised) so the route can log it. Every
        RUNTIME failure is swallowed by the fail-safe and returns the last-good or
        cold-hold value, so KEDA can only ever hold or scale DOWN on a bad metric.

        A param the query does not declare is ignored, as ``_build`` never binds one.
        """
        cfg = self._queries.get(name)
        if cfg is None:
            raise KeyError(name)
        # The cache keys on these alone, so a caller's extra params cannot grow it.
        declared = cfg.get("params", [])
        params = {key: value for key, value in (params or {}).items() if key in declared}
        cache_key = self._cache_key(name, params)
        cold_hold = int(cfg.get("cold_hold", 0))
        client = None
        try:
            sql, ch_params = self._build(cfg, params)
            timeout = int(cfg.get("timeout_seconds", 5))
            client = self._client_get()
            result = client.query(
                sql, parameters=ch_params, settings={"max_execution_time": timeout}
            )
            rows = result.result_rows
            raw = rows[0][int(cfg.get("result_field", 0))] if rows else 0
            value = self._clamp(int(raw), cfg)
            # A failure already returns cold_hold when nothing is held, so holding it
            # adds no information and a flood of distinct param values would grow the cache.
            if value == cold_hold:
                self._cache.pop(cache_key, None)
            else:
                self._cache[cache_key] = value
            return value
        except Exception as exc:  # fail-safe: a metric failure must NEVER reach KEDA
            # Holding last-good (or cold_hold with none) means a broken metric never scales UP.
            reconnect = client is not None and is_connection_error(exc)
            if reconnect:
                self._client_drop(client)
            cached = self._cache.get(cache_key)
            held = cached if cached is not None else cold_hold
            logger.warning(
                "keda-shim query failed; holding last-good/cold value (no scale-up)",
                query=name,
                params=params,
                held=held,
                had_cache=cached is not None,
                reconnect=reconnect,
                error=str(exc),
            )
            return held
