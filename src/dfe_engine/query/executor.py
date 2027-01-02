#  Project:      dfe-engine
#  File:         src/dfe_engine/query/executor.py
#  Purpose:      Secure parameterized view executor with RBAC
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""ViewExecutor -- executes parameterized views via restricted ClickHouse connection.

Security enforcement:
- org_id is ALWAYS injected from AuthContext (clients cannot set it)
- limit is capped at max_limit
- Role checks against view.required_roles
- All parameters are sent via clickhouse-connect server-side binding
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Any

from scalo.logger import logger
from scalo.resilience import ServiceUnavailable

from dfe_engine.auth.models import Scope, ScopedGrant
from dfe_engine.auth.roles import RoleConfig
from dfe_engine.clickhouse.quoting import BARE_REFERENCE, column_reference, quote_identifier
from dfe_engine.query.catalog import RESERVED_PARAMS, ViewCatalog
from dfe_engine.query.models import (
    AuthContext,
    AuthorizationError,
    QueryMetadata,
    QueryOptions,
    ViewDefinition,
)
from dfe_engine.query.result import QueryResult

# ClickHouse's TYPE_MISMATCH, raised when a bound cursor does not parse as its column's type.
_TYPE_MISMATCH = re.compile(r"\bCode: 53\b|\bTYPE_MISMATCH\b")


class ViewExecutionError(Exception):
    """View execution failed."""


class ViewRequestError(ViewExecutionError):
    """The request's options cannot form a valid query. The caller must change them."""


def _holds_role_at(auth: AuthContext, roles: list[str], scope: Scope) -> bool:
    """Whether a grant of one of *roles* covers *scope*, read the way ``authorize`` reads grants."""
    grants = auth.grants or [ScopedGrant(role=name) for name in auth.roles]
    return any(grant.role in roles and grant.scope.covers(scope) for grant in grants)


def _cursor_text(value: Any, option: str = "after_key") -> str:
    """Return a keyset cursor value as the text bound to a ``String`` parameter.

    ClickHouse converts a String constant to the type of the column it is compared
    with, element by element inside a tuple, so one text binding pages a numeric,
    DateTime, Date, UUID or String column by that column's own ordering.

    Raises:
        ViewRequestError: If the value is not a string or a number.
    """
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ViewRequestError(f"{option} must be a string or a number, not {type(value).__name__}")
    return str(value)


class ViewExecutor:
    """Executes parameterized views via a restricted ClickHouse connection.

    Args:
        restricted_client: clickhouse-connect client authenticated as dfe_query_reader
        catalog: ViewCatalog for view discovery
        database: ClickHouse database containing the views
        default_limit: Default row limit if not specified
        max_limit: Maximum allowed row limit
        default_timeout: Default query timeout in seconds
        max_timeout: Maximum allowed timeout in seconds
    """

    def __init__(
        self,
        restricted_client: Any,
        catalog: ViewCatalog,
        database: str = "default",
        default_limit: int = 1000,
        max_limit: int = 100_000,
        default_timeout: int = 30,
        max_timeout: int = 300,
    ):
        self._client = restricted_client
        self._catalog = catalog
        self._database = database
        self._default_limit = default_limit
        self._max_limit = max_limit
        self._default_timeout = default_timeout
        self._max_timeout = max_timeout

    def execute(
        self,
        label: str,
        params: dict[str, Any] | None,
        auth: AuthContext,
        options: QueryOptions | None = None,
        *,
        role_config: RoleConfig | None = None,
        tenant_id: str | None = None,
    ) -> QueryResult:
        """Execute a parameterized view and return results.

        ``tenant_id`` is what the caller's org's rows carry as ``_org_id``. None binds the org's name.
        ``role_config`` is the deployment's live role definitions, which a custom
        role's grants are read from. None reads the built-in roles only.
        """
        view_def = self._catalog.get_view(label)
        options = options or QueryOptions()

        self._check_authorization(view_def, auth, role_config)

        final_params = self._build_params(view_def, params or {}, auth, options)
        if tenant_id is not None:
            final_params["org_id"] = tenant_id
        limit = self._resolve_limit(options)
        offset = options.offset or 0
        sql = self._build_sql(view_def, final_params, limit, offset, options)
        timeout = self._resolve_timeout(options)

        start = time.perf_counter()
        try:
            # No readonly key: the reader's profile pins readonly=2 and ClickHouse refuses a change.
            settings = {"max_execution_time": timeout}
            result = self._client.query(
                sql,
                parameters=final_params,
                settings=settings,
            )
        except ServiceUnavailable:
            raise
        except Exception as e:
            if options.after_key is not None and _TYPE_MISMATCH.search(str(e)):
                # A ViewRequestError's message reaches the caller. ClickHouse's text goes to the log.
                logger.warning("view cursor does not parse", label=label, error=str(e))
                raise ViewRequestError(
                    "after_key or after_tiebreak does not parse as its column's type "
                    "(a timestamp is sent as e.g. '2024-01-15T12:00:00')"
                ) from e
            raise ViewExecutionError(f"Failed to execute view '{label}': {e}") from e

        duration_ms = int((time.perf_counter() - start) * 1000)

        columns = result.column_names
        rows = [dict(zip(columns, row, strict=True)) for row in result.result_rows]

        has_more = len(rows) >= limit
        # _check_paging refuses an offset on a view that caps its own rows.
        takes_offset = not any(p.name == "limit" for p in view_def.parameters)
        metadata = QueryMetadata(
            row_count=len(rows),
            query_duration_ms=duration_ms,
            query_label=label,
            datasource="clickhouse",
            store=self._database,
            request_id=auth.request_id or str(uuid.uuid4()),
            has_more=has_more,
            next_offset=offset + len(rows) if has_more and takes_offset else None,
        )

        return QueryResult(rows=rows, columns=columns, metadata=metadata)

    def list_views(self, namespace: str | None = None) -> list[ViewDefinition]:
        """List available views, optionally filtered by namespace."""
        return self._catalog.list_views(namespace=namespace)

    def get_view(self, label: str) -> ViewDefinition:
        """Get a specific view definition."""
        return self._catalog.get_view(label)

    def _check_authorization(
        self, view_def: ViewDefinition, auth: AuthContext, role_config: RoleConfig | None
    ) -> None:
        from dfe_engine.auth import authorize
        from dfe_engine.settings import get_settings

        settings = get_settings()
        result = authorize(
            auth,
            "query:execute",
            view_def.label,
            enabled=settings.auth.enabled,
            role_config=role_config,
        )
        if not result.allowed and view_def.tenant_isolated and auth.org_id:
            # A role bound at an org's scope grants nothing system-wide.
            result = authorize(
                auth,
                "query:execute",
                view_def.label,
                scope=Scope(type="org", id=auth.org_id),
                role_config=role_config,
            )
        if not result.allowed:
            raise AuthorizationError(f"View '{view_def.label}': access denied ({result.reason})")

        # A cross-org view needs the role system-wide, and an isolated one at the org it reads.
        scope = Scope(type="org", id=auth.org_id) if view_def.tenant_isolated else Scope()
        if view_def.required_roles:
            if not _holds_role_at(auth, view_def.required_roles, scope):
                raise AuthorizationError(
                    f"View '{view_def.label}' requires one of roles: {view_def.required_roles}"
                )

        if not view_def.tenant_isolated and not _holds_role_at(auth, ["admin"], Scope()):
            raise AuthorizationError(
                f"View '{view_def.label}' is not tenant-isolated and requires admin role"
            )

    def _build_params(
        self,
        view_def: ViewDefinition,
        client_params: dict[str, Any],
        auth: AuthContext,
        options: QueryOptions,
    ) -> dict[str, Any]:
        final: dict[str, Any] = {}
        final["org_id"] = auth.org_id

        for param_def in view_def.parameters:
            name = param_def.name
            if name in RESERVED_PARAMS:
                continue
            if name in client_params:
                final[name] = client_params[name]

        param_names = {p.name for p in view_def.parameters}
        if "limit" in param_names:
            final["limit"] = self._resolve_limit(options)
        if "time_from" in param_names and options.time_from:
            final["time_from"] = options.time_from
        if "time_to" in param_names and options.time_to:
            final["time_to"] = options.time_to
        if options.after_key is not None:
            final["_after_key"] = _cursor_text(options.after_key)
        if options.after_tiebreak is not None:
            final["_after_tie"] = _cursor_text(options.after_tiebreak, "after_tiebreak")

        return final

    def _build_sql(
        self,
        view_def: ViewDefinition,
        params: dict[str, Any],
        limit: int,
        offset: int,
        options: QueryOptions,
    ) -> str:
        self._check_paging(view_def, offset, options)
        param_parts = []
        for p in view_def.parameters:
            param_parts.append(f"{p.name}={{{p.name}:{p.clickhouse_type}}}")

        param_str = ", ".join(param_parts)
        view = f"{quote_identifier(self._database)}.{quote_identifier(view_def.name)}"
        view_call = f"{view}({param_str})"
        paging = f"LIMIT {limit} OFFSET {offset}" if offset > 0 else f"LIMIT {limit}"

        if options.order_by:
            direction = options.order_dir
            key = column_reference(options.order_by)
            columns = [key]
            cursors = ["{_after_key:String}"]
            if options.tiebreak_by:
                columns.append(column_reference(options.tiebreak_by))
                cursors.append("{_after_tie:String}")
            order = ", ".join(f"{column} {direction}" for column in columns)
            # The first keyset page sorts on the key too, or its last row is not the next cursor.
            where = ""
            if options.after_key is not None:
                op = ">" if direction == "asc" else "<"
                if len(columns) == 1:
                    where = f"WHERE {key} {op} {cursors[0]} "
                else:
                    where = f"WHERE ({', '.join(columns)}) {op} ({', '.join(cursors)}) "
            return f"SELECT * FROM {view_call} {where}ORDER BY {order} {paging}"  # noqa: S608 - quoted view, order columns pass column_reference, values bound

        if any(p.name == "limit" for p in view_def.parameters):
            return f"SELECT * FROM {view_call}"  # noqa: S608 - quoted view, values bound

        return f"SELECT * FROM {view_call} {paging}"  # noqa: S608 - quoted view, paging is two ints

    @staticmethod
    def _check_paging(view_def: ViewDefinition, offset: int, options: QueryOptions) -> None:
        """Refuse paging options that cannot form a correct page.

        Raises:
            ViewRequestError: On a column that is not a plain name, or any combination
                that would page wrongly.
        """
        # Order columns are spliced into the SQL, since ClickHouse cannot bind an identifier.
        for option in ("order_by", "tiebreak_by"):
            name = getattr(options, option)
            if name and not BARE_REFERENCE.fullmatch(name):
                raise ViewRequestError(f"invalid {option} identifier: {name!r}")
        if options.tiebreak_by and not options.order_by:
            raise ViewRequestError("tiebreak_by needs order_by")
        if options.after_key is not None and not options.order_by:
            raise ViewRequestError("after_key needs order_by to name the column it pages on")
        if options.after_tiebreak is not None and options.after_key is None:
            raise ViewRequestError("after_tiebreak is sent together with after_key")
        if options.after_tiebreak is not None and not options.tiebreak_by:
            raise ViewRequestError("after_tiebreak needs tiebreak_by")
        if options.after_key is not None and options.tiebreak_by and options.after_tiebreak is None:
            raise ViewRequestError("with tiebreak_by set, after_key needs after_tiebreak")
        if options.after_key is not None and offset > 0:
            raise ViewRequestError("after_key and offset cannot be combined")
        pages = options.order_by or options.after_key is not None or offset > 0
        if pages and any(p.name == "limit" for p in view_def.parameters):
            raise ViewRequestError(
                f"view '{view_def.label}' caps its own rows with a limit parameter, so "
                "order_by, after_key and offset cannot page past its first rows; use limit"
            )

    def _resolve_limit(self, options: QueryOptions) -> int:
        if options.limit is not None:
            return min(options.limit, self._max_limit)
        return self._default_limit

    def _resolve_timeout(self, options: QueryOptions) -> int:
        if options.timeout_seconds is not None:
            return min(options.timeout_seconds, self._max_timeout)
        return self._default_timeout


def view_timeout_ceiling(query_views: Any) -> int:
    """The longest a view request may ask for: ``max_timeout``, cut to the reader's ``max_execution_time``."""
    return min(query_views.max_timeout, query_views.max_execution_time)


def build_view_executor(settings: Any) -> ViewExecutor:
    """A ViewExecutor that runs every view as the restricted reader.

    The catalogue lists views through the engine's own connection, because the
    discovery query reads ``system.tables``. The views themselves run only on the
    restricted one.

    Args:
        settings: The engine settings.

    Returns:
        The executor, with its restricted client connected.

    Raises:
        RestrictedReaderUnavailableError: When the reader has no password yet.
    """
    from dfe_engine.query.datasources.clickhouse import ClickHouseAdapter

    qv = settings.query_views
    # `target` selects the connection (auth db). catalog/executor qualify view +
    # table lookups against the data database.
    adapter = ClickHouseAdapter(target=settings.clickhouse.database)
    restricted_client = adapter.get_restricted_client(settings)
    data_db = settings.clickhouse.effective_data_database
    catalog = ViewCatalog(
        client=adapter.manager.get_clickhouse_client(),
        database=data_db,
        cache_ttl=qv.catalog_cache_ttl,
        view_prefix=qv.view_prefix,
    )
    return ViewExecutor(
        restricted_client=restricted_client,
        catalog=catalog,
        database=data_db,
        default_limit=qv.default_limit,
        max_limit=qv.max_limit,
        default_timeout=min(qv.default_timeout, view_timeout_ceiling(qv)),
        max_timeout=view_timeout_ceiling(qv),
    )
