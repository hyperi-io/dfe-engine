#  Project:      dfe-engine
#  File:         src/dfe_engine/services/schema/json_promotion_service.py
#  Purpose:      Discover and promote JSON paths into dedicated schema columns
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""JSON field promotion service.

Discovers the dynamic paths inside a source's ``_json`` ClickHouse column and
promotes selected paths into dedicated, typed schema columns. Each promoted
column carries an ``@source`` directive naming the bare record path (see
``promoted_column_expr``) so dfe-loader fills it from the arriving record.

Two responsibilities, kept separate so the column maths is pure and testable:

* ``discover_paths`` -- runs the ClickHouse discovery / sample / stats queries.
* ``build_promotion_columns`` -- derives ``SchemaColumn`` definitions and
  per-path outcomes with no I/O.
"""

import functools
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from scalo.resilience import ServiceUnavailable

from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.orgs.available_ids import ORG_ID_COLUMN
from dfe_engine.orgs.tenant_scope import org_condition
from dfe_engine.schema.applier import table_exists
from dfe_engine.schema.models import SchemaColumn as MetaSchemaColumn
from dfe_engine.schema_cache import reseed_clears
from dfe_engine.source.expression import ExpressionBuilder, ExpressionValidator
from dfe_engine.source.models import PROMOTED_FIELD_TYPE, SchemaColumn
from dfe_engine.source.type_registry import TypeRegistry

# Standard JSON column name across all schema profiles (timeseries, minimal,
# passthrough). Single source of truth -- import this rather than hard-coding.
JSON_COLUMN = "_json"

_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_IDENT_RE = re.compile(r"[^0-9a-zA-Z]+")


class JsonPromotionError(Exception):
    """Raised when path discovery or promotion fails at the service layer."""


class JsonPromotionScopeError(JsonPromotionError):
    """Raised when a read cannot be held to the caller's orgs."""


@dataclass
class DiscoveredPath:
    """One JSON path discovered inside the ``_json`` column."""

    path: str
    types: list[str]
    is_consistent: bool
    suggested_column_name: str
    promoted_to: str | None = None
    coverage_pct: float | None = None
    distinct_count: int | None = None
    samples: list[str] | None = None
    # Draft column the path would become in a meta-schema (server-derived so the
    # editor does not re-map ClickHouse types). Derived from the first observed
    # type. Check ``is_consistent`` before trusting it for a multi-type path.
    column_type: str | None = None
    column_attributes: list[str] = field(default_factory=list)
    column_expr: str = ""


@dataclass
class PromotionRequest:
    """A single requested promotion (one JSON path -> one column)."""

    json_path: str
    column_name: str | None = None
    data_type: str | None = None
    use_case: str | None = None


@dataclass
class PromotionOutcome:
    """Per-path result of building a promotion column."""

    json_path: str
    status: str  # "ok" | "error"
    column_name: str | None = None
    data_type: str | None = None
    use_case: str | None = None
    # Provenance shown in the API response -- the path inside the JSON column, not
    # the column's directive.
    copy_cel: str | None = None
    error: str | None = None
    column: SchemaColumn | None = field(default=None)


# -- Naming / type helpers (pure) -------------------------------------


def qualified_table(db: str, source: str) -> str:
    """Backtick-quoted ``db.table`` identifier for the discovery queries."""
    return f"{quote_identifier(db)}.{quote_identifier(source)}"


def clickhouse_table_exists(client: Any, db: str, table: str) -> bool:
    """Return whether ``db.table`` is present in ClickHouse.

    Raises:
        SchemaApplyError: ClickHouse could not be read.
    """
    return table_exists(client, db, table)


def json_column_path(path: str) -> str:
    """Where a promoted path still lands in the JSON column (``_json.<path>``).

    Provenance for humans and API responses only -- never the column's directive,
    which reads the arriving record and not the stored JSON column.
    """
    return f"{JSON_COLUMN}.{path}"


def promoted_column_expr(path: str) -> str:
    """The directive a promoted column carries -- ``@source`` on the bare path.

    The single decision point for what a promoted column reads, so the discovery
    preview and the written column cannot drift apart. ``@source`` is the only
    fill directive dfe-loader parses for this shape, and the path is bare because
    the loader reads the arriving record, where the field sits at ``path`` rather
    than under ``_json``.
    """
    return ExpressionBuilder.source(path)


def unreadable_path_reason(path: str) -> str | None:
    """Why the loader would not read ``path`` back out of the column COMMENT.

    The COMMENT is ``@source: <path> - <description>``, so ``" - "`` ends the path
    and ``|`` splits off a fallback value
    (dfe-loader/src/column_meta/mod.rs:342,402). Returns None when the path
    survives the round trip.
    """
    if path != path.strip():
        return "path has leading or trailing whitespace"
    if "|" in path:
        return "path contains '|', which the loader reads as a fallback separator"
    if " - " in path:
        return "path contains ' - ', which ends the directive in the column comment"
    return None


def promoted_path_from_column(column: MetaSchemaColumn) -> str | None:
    """The JSON path a promoted column reads, or None when it is not a promotion.

    ``_field_type: promoted`` is the marker, not the directive: a promoted column
    and an ordinary header column both spell their fill rule ``@source``.
    """
    if getattr(column, "field_type", None) != PROMOTED_FIELD_TYPE:
        return None
    expr = getattr(column, "expr", None)
    if not expr:
        return None
    result = ExpressionValidator.validate(expr)
    if not result.valid or result.directive != "source" or not result.source_field:
        return None
    return result.source_field


_JSON_PRIMITIVE = "json"

# ClickHouse's own families of one type: a UInt8 and an Int64 are both ``integer`` to a DFE schema.
_CH_FAMILIES = (
    (re.compile(r"U?Int(?:8|16|32|64|128|256)"), "Int64"),
    (re.compile(r"Float(?:32|64)"), "Float64"),
    (re.compile(r"FixedString\(\d+\)"), "String"),
    (re.compile(r"DateTime(?:64\(.*\))?"), "DateTime64"),
    (re.compile(r"Date32"), "Date"),
    (re.compile(r"IPv4"), "IPv6"),
    (re.compile(r"Boolean"), "Bool"),
)


def _without_wrappers(ch_type: str) -> str:
    """``ch_type`` with every ``Nullable(...)`` and ``LowCardinality(...)`` removed, at any depth.

    A JSON array reports ``Array(Nullable(Float32))`` where the registry says ``Array(Float32)``,
    and a map's key is ``LowCardinality(String)`` in the registry and ``String`` in a JSON path.
    """
    out: list[str] = []
    closers: list[bool] = []
    i = 0
    while i < len(ch_type):
        wrapper = next(
            (w for w in ("Nullable(", "LowCardinality(") if ch_type.startswith(w, i)), None
        )
        if wrapper:
            closers.append(True)
            i += len(wrapper)
            continue
        char = ch_type[i]
        if char == "(":
            closers.append(False)
        elif char == ")" and closers and closers.pop():
            i += 1
            continue
        out.append(char)
        i += 1
    return "".join(out).replace(" ", "")


def _ch_family(ch_type: str) -> str:
    """The key a ClickHouse type is looked up by: wrappers off, its numeric or date family folded."""
    bare = _without_wrappers(ch_type)
    for pattern, family in _CH_FAMILIES:
        if pattern.fullmatch(bare):
            return family
    return bare


@reseed_clears
@functools.cache
def _primitive_by_ch_family() -> dict[str, str]:
    """Each ClickHouse type the registry maps a primitive to, and the primitive it maps to.

    Read from dfe-schemas ``registries/types.yaml``, so a primitive added there is
    promotable here with no edit. Primitives are walked in sorted order, so where two
    share a ClickHouse type the first wins: ``string`` over ``text``, ``datetime`` over
    ``timestamp``.
    """
    registry = TypeRegistry.default()
    table: dict[str, str] = {}
    for name in registry.primitives:
        table.setdefault(_ch_family(registry.primitive_defaults(name)["ch_type"]), name)
    return table


def ch_dynamic_type_to_primitive(ch_type: str) -> tuple[str, list[str]]:
    """Map a ClickHouse dynamic type to a DFE primitive and its storage attributes.

    The type is one JSONDynamicPathsWithTypes reports. It is matched against the
    ClickHouse type of each primitive in dfe-schemas ``registries/types.yaml``, with
    ``Nullable`` and ``LowCardinality`` removed and the integer, float, date and IP
    families folded. A type no primitive carries (``Array(String)``, ``Tuple``, ``Decimal``)
    falls back to ``json``.
    """
    primitive = _primitive_by_ch_family().get(_ch_family(ch_type), _JSON_PRIMITIVE)
    return primitive, ["nullable"] if primitive == _JSON_PRIMITIVE else []


def suggested_column_name(path: str, existing: set[str]) -> str:
    """Derive a snake_case column name from a dotted JSON path.

    Splits camelCase, replaces dots / non-identifier chars with underscores,
    lowercases, guards a leading digit, then suffixes ``_2``, ``_3``, ... until
    it no longer collides with ``existing``.
    """
    snake = _CAMEL_BOUNDARY_RE.sub("_", path)
    snake = _NON_IDENT_RE.sub("_", snake).strip("_").lower()
    snake = re.sub(r"_+", "_", snake)
    if not snake:
        snake = "field"
    if snake[0].isdigit():
        snake = f"f_{snake}"

    candidate = snake
    suffix = 2
    while candidate in existing:
        candidate = f"{snake}_{suffix}"
        suffix += 1
    return candidate


def promoted_paths(columns: list[MetaSchemaColumn]) -> dict[str, str]:
    """Map already-promoted JSON paths to their column name."""
    out: dict[str, str] = {}
    for col in columns:
        path = promoted_path_from_column(col)
        if path is not None:
            out[path] = col.name
    return out


def list_promoted_json_fields(
    columns: list[MetaSchemaColumn],
) -> list[dict[str, str]]:
    """Promoted columns as ``{name, key}`` entries for API responses.

    ``key`` is where the value also sits in the JSON column (e.g.
    ``_json.user.email``).
    """
    paths = promoted_paths(columns)
    return [
        {"name": col_name, "key": json_column_path(json_path)}
        for json_path, col_name in sorted(paths.items(), key=lambda item: item[1])
    ]


def json_subcolumn(path: str) -> str:
    """SQL accessor for a discovered JSON path, e.g. ``_json.`user.email```.

    The whole dotted path is one backtick-quoted identifier (that is how
    JSONDynamicPathsWithTypes reports nested paths). Any function around ``_json``
    makes ClickHouse read the whole column, so the path is read directly. Rejects
    backticks to keep the identifier injection-safe.
    """
    if "`" in path:
        raise JsonPromotionError(f"Illegal JSON path: {path!r}")
    return f"{JSON_COLUMN}.{quote_identifier(path)}"


def _match_accessor(match_field: str) -> tuple[str, bool]:
    """SQL accessor for a source match field, in the receiver router's spelling.

    The router walks the raw payload by splitting the field on ``.``, so a source
    writes a nested match bare (``tags.collector.type``) and that is the spelling
    this resolves: a bare field is a path inside the JSON column. Only the DFE
    header columns are real columns here -- a match is compared against the shared
    landing table, whose every non-payload column is ``_``-prefixed -- so those
    are referenced directly and a match can still target ``_org_id``.

    ``_json.<path>`` stays accepted for the same path, since the JSON column is
    itself ``_``-prefixed. Rejects backticks either way to keep it injection-safe.

    Returns:
        The accessor, and whether it reads a path inside the JSON column.
    """
    prefix = f"{JSON_COLUMN}."
    if match_field.startswith(prefix):
        return json_subcolumn(match_field[len(prefix) :]), True
    if "`" in match_field:
        raise JsonPromotionError(f"Illegal match field: {match_field!r}")
    if match_field.startswith("_"):
        return quote_identifier(match_field), False
    return json_subcolumn(match_field), True


# The JSON values the receiver's text tests read no text from, by ClickHouse type name.
_NOT_TEXT = "'^(None|Array|JSON|Tuple|Map)'"

# Each receiver test's SQL over the field's text, case-sensitive as the receiver compares.
# ``{param}`` is the bound parameter the test's value is read from.
_TEXT_TESTS = {
    "equals": "{expr} = {{{param}:String}}",
    "not_equals": "{expr} = {{{param}:String}}",
    "includes": "position({expr}, {{{param}:String}}) > 0",
    "starts_with": "startsWith({expr}, {{{param}:String}})",
    "ends_with": "endsWith({expr}, {{{param}:String}})",
}

MatchTest = tuple[str, str | None, str]
"""One receiver test as ``(field, value, operator)``, with a None value for exists."""


def match_condition(
    match_field: str | None,
    match_value: str | None,
    *,
    match_operator: str = "equals",
) -> tuple[str, dict[str, Any]]:
    """SQL boolean condition + params restricting rows to one source's match rule.

    Returns ``("", {})`` when no match is supplied (the source owns its whole
    table). Otherwise compares ``match_field`` using ``match_operator`` --
    used when discovering against the shared catch-all landing table, where a
    source's rows are identified by its match. ``match_field`` is resolved by
    ``_match_accessor``: a bare name targets a JSON subcolumn, the way the
    receiver router reads it, and a ``_``-prefixed name a header column.
    Operands are parameterised (injection-safe), and the field goes through
    ``_match_accessor``, which rejects backticks.

    Each operator selects the rows the receiver's rule for it routes
    (scalo-rs ``docs/pipeline/rules.md``, "Native tests"): every text test is
    case-sensitive and reads a string, number or boolean only, so null, an
    object or an array fails it. ``not_equals`` is the negated ``equals`` and so
    holds there. ``exists`` holds for non-empty text, an object or an array.
    """
    if not match_field:
        return "", {}
    return _test_condition(match_field, match_value, match_operator, param="match_value")


def any_condition(tests: Sequence[MatchTest]) -> tuple[str, dict[str, Any]]:
    """SQL condition + params holding where any of *tests* holds: the receiver's ``any`` group.

    Each test follows :func:`match_condition` and binds its value under its own
    parameter, ``match_value_<index>``, so no value reaches the SQL text. A test with
    no value to compare is refused, because an empty branch would widen the read to
    every row.

    Raises:
        JsonPromotionError: when *tests* is empty, a test names no field, or a test
            has no value to compare.
    """
    if not tests:
        raise JsonPromotionError("an any group holds no tests to match on")
    branches: list[str] = []
    params: dict[str, Any] = {}
    for index, (test_field, value, operator) in enumerate(tests):
        if not test_field:
            raise JsonPromotionError("an any group test names no field")
        sql, bound = _test_condition(test_field, value, operator, param=f"match_value_{index}")
        if not sql:
            raise JsonPromotionError(f"the any group test on {test_field!r} has no value to match")
        branches.append(f"({sql})")
        params.update(bound)
    return " OR ".join(branches), params


def _test_condition(
    match_field: str, match_value: str | None, match_operator: str, *, param: str
) -> tuple[str, dict[str, Any]]:
    """One receiver test over *match_field*, its value bound as *param*."""
    sub, in_json = _match_accessor(match_field)
    op = match_operator or "equals"

    if op == "exists":
        held = f"isNotNull({sub}) AND notEmpty(toString({sub}))"
        if not in_json:
            return held, {}
        # A path that holds an object has no value of its own, only paths below it.
        below = sub.replace(".", ".^", 1)
        return f"({held}) OR ifNull(toString({below}), '{{}}') != '{{}}'", {}

    if not match_value:
        return "", {}

    if op not in _TEXT_TESTS:
        raise JsonPromotionError(f"Unsupported match operator: {op!r}")
    test = _TEXT_TESTS[op].format(expr=f"toString({sub})", param=param)
    if in_json:
        test = f"{test} AND NOT match(dynamicType({sub}), {_NOT_TEXT})"
    params = {param: match_value}
    return (f"NOT ({test})" if op == "not_equals" else test), params


def _match_sql(
    *,
    match_field: str | None,
    match_value: str | None,
    match_operator: str,
    match_any: Sequence[MatchTest] | None,
) -> tuple[str, dict[str, Any]]:
    """The filter for a single test, or for an any group when *match_any* is given."""
    if match_any is not None:
        if match_field is not None:
            raise JsonPromotionError("a match is one test or an any group, not both")
        return any_condition(match_any)
    return match_condition(match_field, match_value, match_operator=match_operator)


def _has_org_id_column(client: Any, db: str, table: str) -> bool:
    """Whether ``db.table`` carries an ``_org_id`` column.

    Raises:
        JsonPromotionError: when ClickHouse cannot answer.
    """
    try:
        rows = client.execute(
            "SELECT 1 FROM system.columns "
            "WHERE database = {db:String} AND table = {tbl:String} AND name = {col:String} "
            "LIMIT 1",
            parameters={"db": db, "tbl": table, "col": ORG_ID_COLUMN},
        )
    except ServiceUnavailable:
        raise
    except Exception as exc:
        raise JsonPromotionError(f"cannot read the columns of {db}.{table}: {exc}") from exc
    return bool(rows)


def row_filter(
    client: Any,
    *,
    db: str,
    source: str,
    match_field: str | None = None,
    match_value: str | None = None,
    match_operator: str = "equals",
    match_any: Sequence[MatchTest] | None = None,
    org_ids: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """SQL condition + params restricting a read of ``db.source`` to one source's rows.

    The match is one test (``match_field``, ``match_value``, ``match_operator``) or an
    any group (``match_any``, see :func:`any_condition`). ``org_ids`` None reads every
    org's rows. Otherwise the condition also binds ``_org_id`` to those tenant ids, as
    the sampler does, and a read that cannot be held to them is refused before any
    row is read.

    Raises:
        JsonPromotionScopeError: if ``org_ids`` is empty, or ``db.source`` carries
            no ``_org_id`` column.
        JsonPromotionError: if the match cannot be expressed, or ClickHouse cannot
            describe the table.
    """
    match_sql, params = _match_sql(
        match_field=match_field,
        match_value=match_value,
        match_operator=match_operator,
        match_any=match_any,
    )
    if org_ids is None:
        return match_sql, params
    if not org_ids:
        raise JsonPromotionScopeError(
            "you belong to no registered org, so there are no rows you may read"
        )
    if not _has_org_id_column(client, db, source):
        raise JsonPromotionScopeError(
            f"{db}.{source} has no {ORG_ID_COLUMN} column, so a read of it cannot be "
            "limited to your orgs"
        )
    held_sql, held_params = org_condition(org_ids)
    where = f"{held_sql} AND ({match_sql})" if match_sql else held_sql
    return where, {**params, **held_params}


# -- Discovery (I/O) --------------------------------------------------


def discover_paths(
    client: Any,
    *,
    db: str,
    source: str,
    existing_columns: list[MetaSchemaColumn],
    match_field: str | None = None,
    match_value: str | None = None,
    match_operator: str = "equals",
    match_any: Sequence[MatchTest] | None = None,
    paths: list[str] | None = None,
    samples: int | None = None,
    stats: bool = False,
    org_ids: list[str] | None = None,
) -> list[DiscoveredPath]:
    """Discover JSON paths in ``db.source._json`` with optional samples/stats.

    When ``match_field``/``match_value`` are supplied, rows are restricted to a
    single source's match rule -- used to discover against the shared catch-all
    landing table before the source has its own table. Without them, the whole
    table is scanned. ``org_ids`` holds every query to those tenant ids
    (:func:`row_filter`). None reads every org.

    Raises:
        JsonPromotionScopeError: when the read cannot be held to ``org_ids``.
        JsonPromotionError: when the underlying ClickHouse query fails (e.g. the
            source table does not exist yet).
    """
    table = qualified_table(db, source)
    promoted = promoted_paths(existing_columns)
    existing_names = {col.name for col in existing_columns}
    match_sql, match_params = row_filter(
        client,
        db=db,
        source=source,
        match_field=match_field,
        match_value=match_value,
        match_operator=match_operator,
        match_any=match_any,
        org_ids=org_ids,
    )

    sql = (
        f"SELECT tup.1 AS path, tup.2 AS type FROM {table} "  # noqa: S608 - table quoted by qualified_table, values bound
        f"ARRAY JOIN JSONDynamicPathsWithTypes(assumeNotNull({JSON_COLUMN})) AS tup "
    )
    if match_sql:
        sql += f"WHERE {match_sql} "
    sql += "GROUP BY path, type"
    params: dict[str, Any] = dict(match_params)
    if paths:
        sql += " HAVING path IN {paths:Array(String)}"
        params["paths"] = paths
    sql += " ORDER BY path"

    try:
        rows = client.execute(sql, parameters=params)
    except JsonPromotionError, ServiceUnavailable:
        raise
    except Exception as exc:
        raise JsonPromotionError(f"JSON path discovery failed: {exc}") from exc

    # Collapse (path, type) rows into one record per path, preserving first-seen
    # type order for stable output.
    types_by_path: dict[str, list[str]] = {}
    for path, ch_type in rows:
        bucket = types_by_path.setdefault(str(path), [])
        if str(ch_type) not in bucket:
            bucket.append(str(ch_type))

    discovered: list[DiscoveredPath] = []
    for path, types in types_by_path.items():
        suggested = suggested_column_name(path, existing_names)
        primitive, attributes = ch_dynamic_type_to_primitive(types[0]) if types else (None, [])
        item = DiscoveredPath(
            path=path,
            types=types,
            is_consistent=len(types) == 1,
            suggested_column_name=suggested,
            promoted_to=promoted.get(path),
            column_type=primitive,
            column_attributes=attributes,
            column_expr=promoted_column_expr(path),
        )
        if samples:
            item.samples = _fetch_samples(client, table, path, samples, match_sql, match_params)
        if stats:
            item.coverage_pct, item.distinct_count = _fetch_stats(
                client, table, path, match_sql, match_params
            )
        discovered.append(item)

    return discovered


def _fetch_samples(
    client: Any,
    table: str,
    path: str,
    n: int,
    match_sql: str = "",
    match_params: dict[str, Any] | None = None,
) -> list[str]:
    """Random, distinct example values for a path (ORDER BY rand())."""
    sub = json_subcolumn(path)
    where = f"{sub} IS NOT NULL"
    if match_sql:
        where += f" AND ({match_sql})"
    sql = (
        f"SELECT DISTINCT toString({sub}) AS value FROM {table} "  # noqa: S608 - table quoted by qualified_table, path refuses backticks, values bound
        f"WHERE {where} ORDER BY rand() LIMIT {{n:UInt32}}"
    )
    try:
        rows = client.execute(sql, parameters={"n": n, **(match_params or {})})
    except ServiceUnavailable:
        raise
    except Exception as exc:
        raise JsonPromotionError(f"Sampling failed for path {path!r}: {exc}") from exc
    return [str(row[0]) for row in rows]


def _fetch_stats(
    client: Any,
    table: str,
    path: str,
    match_sql: str = "",
    match_params: dict[str, Any] | None = None,
) -> tuple[float | None, int | None]:
    """Coverage percentage and approximate distinct count for a path."""
    sub = json_subcolumn(path)
    sql = (
        "SELECT "  # noqa: S608 - table quoted by qualified_table, path refuses backticks, values bound
        f"100.0 * countIf({sub} IS NOT NULL) / count() AS coverage_pct, "
        f"uniqHLL12({sub}) AS distinct_count "
        f"FROM {table}"
    )
    if match_sql:
        sql += f" WHERE {match_sql}"
    try:
        rows = client.execute(sql, parameters=dict(match_params or {}))
    except ServiceUnavailable:
        raise
    except Exception as exc:
        raise JsonPromotionError(f"Stats failed for path {path!r}: {exc}") from exc
    if not rows:
        return None, None
    coverage, distinct = rows[0]
    return (
        float(coverage) if coverage is not None else None,
        int(distinct) if distinct is not None else None,
    )


# -- Row sampling (I/O) -----------------------------------------------


def sample_rows(
    client: Any,
    *,
    db: str,
    source: str,
    match_field: str | None = None,
    match_value: str | None = None,
    match_operator: str = "equals",
    match_any: Sequence[MatchTest] | None = None,
    limit: int = 10,
    org_ids: list[str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Random sample rows from ``db.source``, scoped to a source's match rule.

    When ``match_field``/``match_value`` or ``match_any`` are supplied, rows are
    restricted to a single source's match rule -- used to sample the shared catch-all
    landing table where a source's rows are identified by its match. Without them, the
    whole table is sampled. Intended for inspecting real data while authoring a
    match condition or CEL before any path is promoted. ``org_ids`` holds the read
    to those tenant ids (:func:`row_filter`). None reads every org.

    Returns ``(column_names, rows)`` where each row is a ``column -> value``
    mapping. ``column_names`` is returned even when no rows match, so callers
    still learn the table shape.

    Raises:
        JsonPromotionScopeError: when the read cannot be held to ``org_ids``.
        JsonPromotionError: when the underlying ClickHouse query fails (e.g. the
            source table does not exist yet).
    """
    table = qualified_table(db, source)
    match_sql, match_params = row_filter(
        client,
        db=db,
        source=source,
        match_field=match_field,
        match_value=match_value,
        match_operator=match_operator,
        match_any=match_any,
        org_ids=org_ids,
    )
    sql = f"SELECT * FROM {table} "  # noqa: S608 - table quoted by qualified_table, values bound
    if match_sql:
        sql += f"WHERE {match_sql} "
    sql += "ORDER BY rand() LIMIT {limit:UInt32}"
    params: dict[str, Any] = {"limit": limit, **match_params}

    try:
        columns, rows = client.query_rows(sql, parameters=params)
    except ServiceUnavailable:
        raise
    except Exception as exc:
        raise JsonPromotionError(f"Row sampling failed: {exc}") from exc

    records = [dict(zip(columns, row, strict=True)) for row in rows]
    return list(columns), records


# -- Column building (pure) -------------------------------------------


def build_promotion_columns(
    existing_columns: list[MetaSchemaColumn],
    requests: list[PromotionRequest],
    *,
    type_registry: Any,
    path_types: dict[str, list[str]],
) -> list[PromotionOutcome]:
    """Derive promotion columns + per-path outcomes (no I/O).

    Args:
        existing_columns: current meta-schema version columns.
        requests: requested promotions.
        type_registry: ``TypeRegistry`` for validation.
        path_types: discovered ClickHouse types per JSON path (for auto-derive).

    Returns:
        One ``PromotionOutcome`` per request, in request order. ``ok`` outcomes
        carry the built ``SchemaColumn`` on ``.column``.
    """
    already_promoted = promoted_paths(existing_columns)
    reserved = {col.name for col in existing_columns}
    outcomes: list[PromotionOutcome] = []

    for req in requests:
        path = req.json_path

        if path in already_promoted:
            outcomes.append(
                PromotionOutcome(
                    json_path=path,
                    status="error",
                    error=f"path already promoted to column '{already_promoted[path]}'",
                )
            )
            continue

        unreadable = unreadable_path_reason(path)
        if unreadable:
            outcomes.append(PromotionOutcome(json_path=path, status="error", error=unreadable))
            continue

        # Resolve the primitive type.
        if req.data_type:
            primitive, attributes = req.data_type, []
        else:
            types = path_types.get(path)
            if not types:
                outcomes.append(
                    PromotionOutcome(
                        json_path=path,
                        status="error",
                        error=f"path {path!r} not found in {JSON_COLUMN}",
                    )
                )
                continue
            if len(types) > 1:
                outcomes.append(
                    PromotionOutcome(
                        json_path=path,
                        status="error",
                        error=(
                            f"type conflict: {' | '.join(types)} -- declare data_type explicitly"
                        ),
                    )
                )
                continue
            primitive, attributes = ch_dynamic_type_to_primitive(types[0])

        # Resolve the column name (explicit names must not collide, suggested
        # names auto-suffix).
        if req.column_name:
            column_name = req.column_name
            if column_name in reserved:
                outcomes.append(
                    PromotionOutcome(
                        json_path=path,
                        status="error",
                        error=f"column name '{column_name}' already exists",
                    )
                )
                continue
        else:
            column_name = suggested_column_name(path, reserved)

        copy_cel = json_column_path(path)
        column = SchemaColumn(
            name=column_name,
            type=primitive,
            attribute=attributes,
            use_case=req.use_case,
            expr=promoted_column_expr(path),
            comment=f"Promoted from {copy_cel}",
            field_type=PROMOTED_FIELD_TYPE,
        )

        errors = column.validate_against_registry(type_registry)
        if errors:
            outcomes.append(
                PromotionOutcome(
                    json_path=path,
                    status="error",
                    error="; ".join(errors),
                )
            )
            continue

        reserved.add(column_name)
        outcomes.append(
            PromotionOutcome(
                json_path=path,
                status="ok",
                column_name=column_name,
                data_type=primitive,
                use_case=req.use_case,
                copy_cel=copy_cel,
                column=column,
            )
        )

    return outcomes


def promotion_preview_ddl(
    table_name: str,
    columns: list[SchemaColumn],
    *,
    db: str,
) -> list[str]:
    """ALTER TABLE statements that would realise the promoted columns.

    One ADD COLUMN per column (carrying the ``@source`` directive in its COMMENT),
    plus an ADD INDEX for any column with an index use_case.
    """
    from dfe_engine.schema.schema_ddl import DDLConfig, DDLGenerator
    from dfe_engine.source.type_registry import TypeRegistry

    generator = DDLGenerator(TypeRegistry.default())
    config = DDLConfig(db=db)
    statements: list[str] = []
    for column in columns:
        statements.append(generator.generate_alter_add_column(table_name, column, config).strip())
        for index_stmt in generator.generate_alter_add_indexes(table_name, column, config):
            statements.append(index_stmt.strip())
    return statements
