"""Hunt output schema -- dynamic column generation from common header profile.

The hunt results table schema is composed from two sources:
1. Common header columns (loaded from a profile, default 'timeseries')
2. Hunt-specific detection columns (matched_uuid, rule metadata)

This replaces hardcoded INSERT/SELECT templates with a schema-driven
approach. The output is always lean: common header columns + matched record
UUID + rule metadata + _json copy of the matched record.

The rule's WHERE runs in a subquery over the source, and the rule metadata is
projected outside it. ClickHouse resolves a name in WHERE to a SELECT alias
before a column, so a ``'high' AS severity`` beside the rule would stand in for
a source's own ``severity`` column. The engine's own conditions name each column
through :func:`row_alias`.

Usage:
    from dfe_engine.hunts.hunt_output import HuntResultSchema

    schema = HuntResultSchema()  # loads timeseries profile
    insert_cols = schema.insert_columns()
    select_expr = schema.select_expression(
        rule_id="win_priv_esc_01",
        rule_name="Windows Privilege Escalation",
        source_table="windows_audit",
        hunt_name="windows_detection_hunt",
        severity="high",
    )
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache

from scalo.logger import logger

from dfe_engine.schema_cache import reseed_clears

from ..clickhouse.quoting import quote_identifier, quote_literal
from ..orgs.available_ids import ORG_ID_COLUMN
from ..schema.schema_loader import SchemaLoader, hunt_schema_path

WINDOW_TOKEN = "{window}"  # noqa: S105, RUF100 - a SQL template placeholder
# The runner fills it with the conjunct leaving out source rows this rule already detected.
UNSEEN_TOKEN = "{unseen}"  # noqa: S105, RUF100 - a SQL template placeholder

# Common header columns to copy from source -> hunt results.
# These are the columns we SELECT from the source table.
# Other profile columns (like _raw, _tags) are NOT copied --
# the full record is available via _json.
_HEADER_COLUMNS_TO_COPY = frozenset(
    {
        "_timestamp",
        "_timestamp_load",
        "_org_id",
    }
)

# Columns that exist on the hunt results table but are generated
# by ClickHouse defaults (not from the source SELECT).
_HEADER_COLUMNS_GENERATED = frozenset(
    {
        "_uuid",  # generateUUIDv7() -- new UUID for the hunt result row
        "_source",  # set by the hunt engine to identify the hunt
    }
)


@dataclass(frozen=True)
class HuntDetectionColumn:
    """A hunt-specific detection column."""

    name: str
    select_expr: str | None = None  # source column copied, None = literal injected at query time


# The detection column the hunt engine fills from a column of the matched source row.
_COPIED_FROM_SOURCE = {"matched_uuid": "_uuid"}


@reseed_clears
@cache
def hunt_detection_columns() -> tuple[HuntDetectionColumn, ...]:
    """The hunt-specific columns appended after the common header, as dfe-schemas declares them.

    Read from ``hunts/results.yaml``, the file the ``detection`` table is built from, so the
    INSERT can never name a column the table lacks.
    """
    declared = SchemaLoader.load_columns(hunt_schema_path("results.yaml"))
    return tuple(
        HuntDetectionColumn(name=column.name, select_expr=_COPIED_FROM_SOURCE.get(column.name))
        for column in declared
    )


def results_table_columns() -> frozenset[str]:
    """Column names present on the hunt results table.

    Used by alert grouping to tell a direct column reference from a ``_json`` field
    extraction.
    """
    return (
        _HEADER_COLUMNS_TO_COPY
        | _HEADER_COLUMNS_GENERATED
        | frozenset(dc.name for dc in hunt_detection_columns())
        | frozenset({"_json"})
    )


def row_alias(where_clause: str) -> str:
    """The name a statement gives its source table, so a condition can say which column it means.

    It is a digest of the caller's own text, so that text can't hold the name. It has
    spaces, which :func:`~dfe_engine.schema.schema_ddl.unsafe_ident_reason` refuses in
    a column name, so no column of the source shadows it. The same text always gives
    the same name.

    Args:
        where_clause: Every condition of the caller's that runs beside the engine's.

    Returns:
        The name, backtick-quoted.
    """
    return quote_identifier(_row_name(where_clause))


def _row_name(where_clause: str) -> str:
    return f"dfe row {hashlib.sha384(where_clause.encode()).hexdigest()[:40]}"


def tenant_condition(tenant_ids: Sequence[str], row: str = "") -> str:
    """The conjunct holding a read to ``tenant_ids``, as quoted literals.

    Literals, not a bind slot: binding would parse the rule's own text for placeholders.

    Args:
        tenant_ids: The tenant ids the rows may carry.
        row: The :func:`row_alias` of the source, needed beside a caller's condition.

    Raises:
        ValueError: If ``tenant_ids`` is empty, since the read would match nothing.
    """
    if not tenant_ids:
        raise ValueError("a read held to no org would match nothing")
    column = f"{row}.{ORG_ID_COLUMN}" if row else ORG_ID_COLUMN
    return f"{column} IN ({', '.join(quote_literal(t) for t in tenant_ids)})"


def matching_rows(
    source_db: str,
    source_table: str,
    columns: Sequence[str],
    where_clause: str,
    timestamp_placeholder: str,
    *,
    tenant_ids: Sequence[str] | None = None,
    unseen_condition: str = "",
) -> str:
    """Build the subquery yielding ``columns`` of the source rows the window and rule match.

    The rule runs where only the source table's own columns are in scope, so no
    alias the outer query gives a label or a count can shadow one it reads. The
    hunt runner's statements and the volume preview all read through here, so a
    rule matches the same rows in each.

    The window, the orgs, the overlap test and ``columns`` name the source through
    :func:`row_alias`. ``columns`` get their own names back one level up, because an
    alias ``_json`` beside the rule would have each path it reads load the whole column.

    Args:
        source_db: Source database, backtick-quoted here.
        source_table: Source table, backtick-quoted here.
        columns: Source columns the outer query reads, or ``*`` alone for each it selects.
        where_clause: Detection logic (without time bounds).
        timestamp_placeholder: The time-window condition, its column named through
            :func:`row_alias`, or the placeholder the runner fills with one.
        tenant_ids: The orgs the read is held to, as their own conjunct. None reads every org.
        unseen_condition: The conjunct leaving out rows already detected, or the
            placeholder the runner fills with one. Empty reads every match.

    Returns:
        The parenthesised subquery, to follow ``FROM``.

    Raises:
        ValueError: If ``tenant_ids`` is empty, since the read would match nothing.
    """
    name = _row_name(where_clause)
    row = quote_identifier(name)
    where_parts = [timestamp_placeholder]
    if tenant_ids is not None:
        where_parts.append(tenant_condition(tenant_ids, row))
    if unseen_condition:
        where_parts.append(unseen_condition)
    if where_clause.strip():
        # On its own lines, so a rule ending in a line comment cannot comment out the bracket.
        where_parts.append(f"(\n{where_clause.strip()}\n    )")
    condition = " AND ".join(where_parts)
    # Source is hunt configuration text, so it can only ever name a table.
    source = f"{quote_identifier(source_db)}.{quote_identifier(source_table)}"
    matched = f"    FROM {source} AS {row}\n    WHERE {condition}\n"
    if tuple(columns) == ("*",):
        return f"(\n    SELECT {row}.*\n{matched})"
    # Named, never *, which leaves out a MATERIALIZED or ALIAS column such as a source's _uuid.
    inner = {column: quote_identifier(f"{name} {column}") for column in columns}
    copied = ", ".join(f"{row}.{quote_identifier(c)} AS {alias}" for c, alias in inner.items())
    renamed = ", ".join(f"{alias} AS {quote_identifier(c)}" for c, alias in inner.items())
    return f"(\n    SELECT {renamed}\n    FROM (\n    SELECT {copied}\n{matched}    )\n)"  # noqa: S608 - quoted names, the condition is the rule itself


class HuntResultSchema:
    """Dynamic hunt results schema composed from common header + detection columns.

    Loads the common header profile (default: timeseries) and builds
    column lists for INSERT and SELECT operations. The _json column
    is always included for a full copy of the matched record.

    The schema is driven by the profile YAML, not hardcoded -- if the
    common header changes, hunt output adapts automatically.
    """

    def __init__(
        self,
        profile_name: str = "timeseries",
        profiles_dir: str | None = None,
        include_json_copy: bool = True,
    ):
        self._profile_name = profile_name
        self._include_json_copy = include_json_copy
        self._profile_columns = SchemaLoader.load_profile(profile_name, profiles_dir=profiles_dir)
        self._header_copy_columns = [
            col for col in self._profile_columns if col.name in _HEADER_COLUMNS_TO_COPY
        ]
        self._has_json = any(col.name == "_json" for col in self._profile_columns)

        if include_json_copy and not self._has_json:
            logger.warning(
                f"Profile '{profile_name}' has no _json column. "
                "Hunt results will not include a JSON copy of matched records."
            )

    @property
    def profile_name(self) -> str:
        """The header profile the result table is built on."""
        return self._profile_name

    def insert_columns(self) -> list[str]:
        """Column names for the INSERT INTO clause.

        Returns the ordered list of columns that the INSERT statement
        should target. Generated columns (_uuid, _source) are excluded
        since ClickHouse fills those via DEFAULT.
        """
        cols = [col.name for col in self._header_copy_columns]
        cols.extend(dc.name for dc in hunt_detection_columns())
        if self._include_json_copy and self._has_json:
            cols.append("_json")
        return cols

    def _source_columns(self) -> list[str]:
        """Source columns the SELECT expression reads, in the order it reads them."""
        cols = [col.name for col in self._header_copy_columns]
        cols.extend(dc.select_expr for dc in hunt_detection_columns() if dc.select_expr)
        if self._include_json_copy and self._has_json:
            cols.append("_json")
        return cols

    def select_expression(
        self,
        *,
        rule_id: str,
        rule_name: str,
        source_table: str,
        hunt_name: str,
        severity: str,
        rule_author: str = "",
        rule_tags: Sequence[str] = (),
    ) -> str:
        """Build the SELECT column expression for a hunt rule.

        Generates a SELECT clause that produces the lean output:
        common header columns from the source, rule metadata as
        literals, and optionally _json for the full record copy.

        Args:
            rule_id: Rule identifier.
            rule_name: Human-readable rule name.
            source_table: Source table being scanned.
            hunt_name: Parent hunt name.
            severity: Detection severity level.
            rule_author: Who wrote the rule.
            rule_tags: The rule's tags.

        Returns:
            SELECT expression string (without the SELECT keyword).
        """
        parts: list[str] = []

        # Common header columns from source
        for col in self._header_copy_columns:
            parts.append(col.name)

        # Hunt detection columns
        texts = {
            "rule_id": rule_id,
            "rule_name": rule_name,
            "source_table": source_table,
            "hunt_name": hunt_name,
            "severity": severity,
            "rule_author": rule_author,
        }
        literals = {name: quote_literal(text) for name, text in texts.items()}
        tags = ", ".join(map(quote_literal, rule_tags))
        literals["rule_tags"] = f"CAST([{tags}], 'Array(String)')"
        for dc in hunt_detection_columns():
            if dc.select_expr:
                parts.append(f"{dc.select_expr} AS {dc.name}")
            else:
                parts.append(f"{literals[dc.name]} AS {dc.name}")

        # JSON copy of the full matched record
        if self._include_json_copy and self._has_json:
            parts.append("_json")

        return ",\n    ".join(parts)

    def build_insert_select(
        self,
        *,
        target_db: str,
        target_table: str,
        source_db: str,
        source_table: str,
        where_clause: str,
        rule_id: str,
        rule_name: str,
        hunt_name: str,
        severity: str,
        rule_author: str = "",
        rule_tags: Sequence[str] = (),
        timestamp_placeholder: str = "{timestamp_condition}",
        tenant_ids: Sequence[str] | None = None,
        unseen_condition: str = "",
    ) -> str:
        """Build a complete INSERT INTO ... SELECT statement.

        This is the primary method for generating hunt rule SQL.
        The WHERE clause should contain the detection logic only --
        time bounds are injected via the timestamp placeholder. Both run in
        a subquery over the source (:func:`matching_rows`), so the rule reads
        the source's own ``severity`` rather than the label of that name.

        Args:
            target_db: Target database (usually org_id), backtick-quoted here.
            target_table: Hunt results table name, backtick-quoted here.
            source_db: Source database (usually org_id), backtick-quoted here.
            source_table: Source table to scan, backtick-quoted here.
            where_clause: Detection logic (without time bounds).
            rule_id: Rule identifier.
            rule_name: Human-readable rule name.
            hunt_name: Parent hunt name.
            severity: Detection severity level.
            rule_author: Who wrote the rule.
            rule_tags: The rule's tags.
            timestamp_placeholder: Placeholder for checkpoint time bounds.
            tenant_ids: The orgs the statement may read. None reads every org.
            unseen_condition: The conjunct leaving out rows already detected, or empty.

        Returns:
            Complete SQL statement string.
        """
        insert_cols = ", ".join(self.insert_columns())
        select_expr = self.select_expression(
            rule_id=rule_id,
            rule_name=rule_name,
            source_table=source_table,
            hunt_name=hunt_name,
            severity=severity,
            rule_author=rule_author,
            rule_tags=rule_tags,
        )

        matched = matching_rows(
            source_db,
            source_table,
            self._source_columns(),
            where_clause,
            timestamp_placeholder,
            tenant_ids=tenant_ids,
            unseen_condition=unseen_condition,
        )

        # Target is hunt configuration text, so it can only ever name a table.
        target = f"{quote_identifier(target_db)}.{quote_identifier(target_table)}"
        return (
            f"INSERT INTO {target}\n    ({insert_cols})\nSELECT\n    {select_expr}\nFROM {matched}"
        )
