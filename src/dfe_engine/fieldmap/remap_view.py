#  Project:      dfe-engine
#  File:         fieldmap/remap_view.py
#  Purpose:      The one builder of naming-standard views over a source's table
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Naming-standard views over a source's landing table.

A view is a ClickHouse ``VIEW`` over ONE source's table that re-projects it as the
field names of a naming standard (Sigma, ECS, Splunk CIM, OCSF, or one an operator
adds). It is named ``{table}_{standard}``.

:func:`build_source_view_ddl` takes the resolved field map and the table's columns.
A field reads its column when the table has it, else a dotted path inside ``_json``
when the map gives one (``_json.`path```, as text or a declared type), else it is
left out.
"""

import re
from collections.abc import Collection, Mapping

from pydantic import BaseModel, Field, field_validator, model_validator
from scalo.logger import logger

from dfe_engine.clickhouse.function_guard import (
    CallNotPermittedError,
    refuse_more_than_a_declaration,
)
from dfe_engine.clickhouse.quoting import quote_identifier, quote_literal
from dfe_engine.schema.schema_ddl import unsafe_ident_reason
from dfe_engine.source.models import STANDARD_NAME_PATTERN, FieldTarget
from dfe_engine.source.type_registry import MAX_COLUMN_TEXT_LENGTH

# Standard JSON column name across all schema profiles. The canonical constant
# lives at services.schema.json_promotion_service.JSON_COLUMN. Kept as a single
# literal here (as in sampling/clickhouse_reader) to avoid a service-layer import
# from the fieldmap package - keep the two in step if the column is ever renamed.
JSON_COLUMN = "_json"

# A name with a position, as in process.args[1], which counts from 0.
LIST_ITEM = re.compile(r"(?P<name>.+)\[(?P<item>\d{1,4})\]")

# Declared types a JSON-derived column reads with ClickHouse's to<T>OrNull, bare or Nullable.
_NUMERIC = r"U?Int(?:8|16|32|64|128|256)|Float32|Float64"
_NUMERIC_TYPE_RE = re.compile(rf"^(?:({_NUMERIC})|Nullable\(({_NUMERIC})\))\Z")

# Declared String types, which a CAST from Dynamic never fails to produce.
_STRING_TYPE_RE = re.compile(
    r"^(?:String|Nullable\(String\)|LowCardinality\(String\)|LowCardinality\(Nullable\(String\)\))\Z"
)


class RemapViewError(ValueError):
    """Raised when a view definition cannot be rendered to safe DDL."""


# -- Definition model ----------------------------------------


class RemapColumn(BaseModel):
    """One column exposed by a remap view.

    Maps a standard ``field`` (the alias the view exposes) to EITHER a real table
    column (``source_column``) OR a dotted path inside the source's ``_json``
    column (``json_path``) - exactly one of the two. ``type`` is an optional
    ClickHouse type for the value. A JSON-derived column without one reads as
    ``Nullable(String)``, and with one reads NULL in a row whose value does not
    convert.
    """

    field: str = Field(description="Standard field name (the view alias)")
    source_column: str | None = Field(default=None, description="A real column on the source table")
    json_path: str | None = Field(
        default=None,
        description="A dotted path inside _json (e.g. 'EventID', 'process.command_line')",
    )
    type: str | None = Field(
        default=None,
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description="Optional ClickHouse type for the value (e.g. 'String', 'UInt32')",
    )

    @model_validator(mode="after")
    def _exactly_one_source(self) -> RemapColumn:
        """Require exactly one of ``source_column`` / ``json_path`` per column."""
        has_col = bool(self.source_column)
        has_json = bool(self.json_path)
        if has_col == has_json:
            raise ValueError(
                f"column {self.field!r}: set exactly one of 'source_column' or 'json_path'"
            )
        return self

    @property
    def is_json_derived(self) -> bool:
        """True when this column is extracted from a path inside ``_json``."""
        return bool(self.json_path)


class RemapViewDefinition(BaseModel):
    """A remap-view definition for one source under one naming standard.

    The generated view targets table ``source_name`` (override with ``table_name``)
    and is named ``{table}_{standard}``. ``include_source_columns`` appends
    ``SELECT *`` so the base table columns remain visible alongside the
    standard-aligned aliases.
    """

    standard: str = Field(description="Naming standard (sigma, ecs, cim, ...)")
    source_name: str = Field(description="The _source label the view is for")
    description: str = Field(default="", description="Human-readable description")
    columns: list[RemapColumn] = Field(
        default_factory=list, description="Standard-aligned column mappings"
    )
    include_source_columns: bool = Field(
        default=True, description="Also SELECT * (keep the base table columns in the view)"
    )

    @field_validator("standard")
    @classmethod
    def _validate_standard(cls, v: str) -> str:
        v = v.lower()
        if not STANDARD_NAME_PATTERN.match(v):
            raise ValueError(f"standard {v!r} must match [a-z][a-z0-9_]*")
        return v


# -- DDL generation ------------------------------------------


def _safe_ident(name: str, *, what: str) -> str:
    r"""Validate a bare identifier for a backtick-quoted DDL position.

    Rejects a backtick (which would break out of ``\`...\``` quoting), whitespace,
    and the DDL control chars ``; ( ) ' " \``. The charset rule is
    ``schema_ddl.unsafe_ident_reason`` (ONE rule, two exception paths). Governed,
    RBAC'd, git-stored values, checked as defence in depth (the discipline
    json_promotion_service applies to its JSON subcolumn accessor).
    """
    if not name:
        raise RemapViewError(f"empty {what}")
    if unsafe_ident_reason(name) is not None:
        raise RemapViewError(f"illegal {what}: {name!r}")
    return name


def _quoted_ident(name: str, *, what: str) -> str:
    """A checked identifier, backtick-quoted for the ``db.object`` positions.

    A source name may carry a hyphen, and unquoted ``db.my-source`` parses as a
    subtraction, so every one of these is quoted rather than only the ones that
    would otherwise break.
    """
    return f"`{_safe_ident(name, what=what)}`"


def _safe_type(ch_type: str) -> str:
    """An operator-declared ClickHouse type, refused unless it is one type and no more."""
    if ch_type != ch_type.strip():
        raise RemapViewError(f"illegal ClickHouse type: {ch_type!r}")
    try:
        refuse_more_than_a_declaration(ch_type, subject=f"The type {ch_type!r}")
    except CallNotPermittedError as exc:
        raise RemapViewError(f"illegal ClickHouse type: {exc}") from exc
    return ch_type


def _json_accessor(json_path: str) -> str:
    """Dynamic-subcolumn accessor for a path inside ``_json``, or one item of a list of text.

    The WHOLE dotted path is ONE backtick-quoted identifier, as in
    json_promotion_service.json_subcolumn. Rejects a backtick to keep it injection-safe.
    """
    if "`" in json_path:
        raise RemapViewError(f"illegal json_path (backtick): {json_path!r}")
    if not json_path:
        raise RemapViewError("empty json_path")
    if item := LIST_ITEM.fullmatch(json_path):
        items = f"{JSON_COLUMN}.{quote_identifier(item['name'])}"
        found = f"dynamicElement({items}, 'Array(Nullable(String))')[{int(item['item']) + 1}]"
        # Dynamic, as every other path is, because a NULL string fails a CAST to String.
        return f"CAST({found} AS Dynamic)"
    return f"{JSON_COLUMN}.{quote_identifier(json_path)}"


def _json_typed(accessor: str, ch_type: str | None) -> str:
    """Read a ``_json`` path as ``ch_type`` without failing on a row whose value is another type.

    The path is ``Dynamic``, so its type can differ row to row, and a CAST or a typed
    comparison fails the whole query on the first row it cannot convert. Each form
    here gives NULL for that row instead.
    """
    if not ch_type:
        # Nullable keeps a missing path NULL, so `field is null` still finds it.
        return f"CAST({accessor} AS Nullable(String))"
    safe = _safe_type(ch_type)
    numeric = _NUMERIC_TYPE_RE.match(safe)
    if numeric:
        return f"to{numeric.group(1) or numeric.group(2)}OrNull(toString({accessor}))"
    if _STRING_TYPE_RE.match(safe):
        return f"CAST({accessor} AS {safe})"
    return f"accurateCastOrNull(toString({accessor}), {quote_literal(safe)})"


def json_text(json_path: str) -> str:
    """SQL for a path inside ``_json`` as text, NULL where the event has none.

    Raises:
        RemapViewError: The path is empty or holds a backtick.
    """
    return _json_typed(_json_accessor(json_path), None)


def json_missing(json_path: str) -> str:
    """SQL for whether the event has nothing at a path inside ``_json``.

    A path that holds an object has no value of its own, only paths below it.

    Raises:
        RemapViewError: The path is empty or holds a backtick.
    """
    text = json_text(json_path)
    if LIST_ITEM.fullmatch(json_path):
        return f"({text} IS NULL)"
    below = f"{JSON_COLUMN}.^{quote_identifier(json_path)}"
    return f"({text} IS NULL AND ifNull(toString({below}), '{{}}') = '{{}}')"


def _column_select_expr(col: RemapColumn) -> str:
    """Render one column to a ``<expr> AS `<field>``` SELECT term."""
    alias = _safe_ident(col.field, what="field")
    if col.is_json_derived:
        accessor = _json_accessor(col.json_path or "")
        expr = _json_typed(accessor, col.type)
        if LIST_ITEM.fullmatch(col.json_path or ""):
            # A plain string type would read an item the list lacks as ''.
            expr = f"if(isNull({accessor}), NULL, {expr})"
    else:
        expr = f"`{_safe_ident(col.source_column or '', what='source_column')}`"
        if col.type:
            expr = f"CAST({expr} AS {_safe_type(col.type)})"
    return f"{expr} AS `{alias}`"


def build_remap_view_ddl(
    definition: RemapViewDefinition,
    *,
    db: str = "{db}",
    table_name: str | None = None,
) -> str:
    """Render a ``CREATE OR REPLACE VIEW`` DDL from a remap-view definition.

    The view is named ``{table}_{standard}`` over table ``{table}`` (``table``
    defaults to the definition's ``source_name``). Each declared column becomes a
    standard-aligned alias. A JSON-derived column is extracted from ``_json`` with
    the dynamic-subcolumn idiom and read as text or its declared type. ``{db}`` is a
    placeholder the deployer substitutes, consistent with the schema DDL writer.

    Raises:
        RemapViewError: An identifier, json_path, or declared CAST type fails
            the injection-safety validation.
    """
    # `db` is normally the "{db}" placeholder the deployer substitutes, but a caller
    # may pass a real database name (a user-supplied param). Either way it is
    # checked and quoted: the substitution is a plain string replace, so the
    # placeholder lands inside the backticks the deployed name needs.
    quoted_db = _quoted_ident(db, what="db")
    table = _safe_ident(table_name or definition.source_name, what="table_name")
    quoted_table = f"`{table}`"
    quoted_view = _quoted_ident(f"{table}_{definition.standard}", what="view_name")

    select_terms = [_column_select_expr(col) for col in definition.columns]
    if definition.include_source_columns:
        select_terms.append("*")
    if not select_terms:
        select_terms = ["*"]

    body = ",\n    ".join(select_terms)
    return (
        f"CREATE OR REPLACE VIEW {quoted_db}.{quoted_view} AS\n"
        f"SELECT\n    {body}\n"
        f"FROM {quoted_db}.{quoted_table};\n"
    )


# -- One source's view ---------------------------------------


def remap_columns(
    mappings: Mapping[str, str | FieldTarget],
    table_columns: Collection[str],
    *,
    view_name: str,
    include_source_columns: bool = True,
) -> list[RemapColumn]:
    """The columns a view over a table holding *table_columns* can carry, by field name.

    One column that is not on the table makes ClickHouse refuse the whole view, so a
    field with neither its column nor a readable ``_json`` path is left out and
    logged. A view alias that equals a table column hides that column, so a ``_json``
    fallback named like one is left out too.

    Args:
        mappings: Resolved standard_field -> column name or field target.
        table_columns: Column names on the view's table.
        view_name: The view the mappings are for, named in the log lines.
        include_source_columns: Whether the view also selects the table's columns.
    """
    available = set(table_columns)
    columns: list[RemapColumn] = []
    dropped: dict[str, str] = {}
    for field, target in sorted(mappings.items()):
        if isinstance(target, str):
            column, json_path, ch_type = target, None, None
        else:
            column, json_path, ch_type = target.column, target.json_path, target.type
        hides = include_source_columns and field in available
        if column and column in available:
            if hides and field != column:
                logger.debug(f"View {view_name!r}: {field!r} hides the table's own column")
            columns.append(RemapColumn(field=field, source_column=column, type=ch_type))
        elif json_path and JSON_COLUMN in available and not hides:
            columns.append(RemapColumn(field=field, json_path=json_path, type=ch_type))
        else:
            dropped[field] = column or f"{JSON_COLUMN}.{json_path}"
    if dropped:
        logger.debug(
            f"View {view_name!r}: left out {len(dropped)} of {len(mappings)} fields the table "
            f"can't answer: {dropped}"
        )
    if mappings and not columns:
        logger.info(
            f"View {view_name!r} not rendered: none of its {len(mappings)} fields "
            "can be read from the table"
        )
    return columns


def build_source_view_ddl(
    standard: str,
    table_name: str,
    mappings: Mapping[str, str | FieldTarget],
    table_columns: Collection[str],
    *,
    db: str = "{db}",
    include_source_columns: bool = True,
) -> str | None:
    """The ``{table}_{standard}`` view DDL, or None when no field can be read.

    Args:
        standard: The naming standard.
        table_name: The source's table.
        mappings: Resolved standard_field -> column name or field target.
        table_columns: Column names on the table.
        db: Target database, or the ``{db}`` placeholder the deployer substitutes.
        include_source_columns: Also select the table's own columns.

    Raises:
        RemapViewError: An identifier, json_path or declared type fails validation.
    """
    columns = remap_columns(
        mappings,
        table_columns,
        view_name=f"{table_name}_{standard}",
        include_source_columns=include_source_columns,
    )
    if not columns:
        return None
    definition = RemapViewDefinition(
        standard=standard,
        source_name=table_name,
        columns=columns,
        include_source_columns=include_source_columns,
    )
    return build_remap_view_ddl(definition, db=db)
