#  Project:      dfe-engine
#  File:         hunts/rule_compiler.py
#  Purpose:      Compile a hunt's rule names into the INSERT ... SELECT it runs
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Turn a hunt's `rules` (rule YAML names) into the statements the worker runs.

A hunt written by ``POST /api/v1/hunts`` carries rule NAMES, never SQL. This is
the missing half of that path: each named rule's detection WHERE clause, plus the
hunt's source and target, become one

    INSERT INTO <target> (...) SELECT ... FROM (
        SELECT <columns> FROM <source> AS <row> WHERE {window} AND (<rule>)
    ) LIMIT <cap>

composed by :class:`~dfe_engine.hunts.hunt_output.HuntResultSchema`, so hunt output
keeps the schema's shape instead of a second definition of it. One statement per
rule, because rule id, rule name and severity are literals in the SELECT and a
merged statement could not carry a different set per matched row. Those labels
sit outside the subquery the rule runs in, so a rule on a source column named
``severity`` or ``rule_id`` reads the column, not the label.

The LIMIT is the per-rule, per-run detection cap. A rule that matches everything
would otherwise write its whole window into the detection table on every fire.
Each statement also carries the two it needs when it hits that cap: a count of
every match in the window, and the INSERT of one summary row carrying that count,
so a truncated run says how much it left out.

A rule that cannot be compiled (file missing, no detection logic, no source or no
target to resolve) is logged and refused, as is one whose condition calls a
ClickHouse function reading outside the row or sending it to another service --
the statement runs as a user that may write, so ClickHouse cannot be asked to
refuse that call. So is one whose target is not a plain ``table`` or
``database.table``: ``INSERT INTO FUNCTION url(...)`` would send every detection
row off the box. Its source is held to the same rule, since ``FROM url(...)``
reads another host and a name carrying a bracket or a comment rewrites the
statement, except that a source may carry ``-``: a source table takes its
source's label as its name, and both parts are backtick-quoted. A source named
without a database is read from the data database the caller passes.

One refused rule leaves the whole hunt with nothing to run. Its rules share one
watermark, so running the others would advance it past windows the refused rule
never scanned. A hunt with nothing to run is a hard failure in the worker, which
holds the watermark until every rule compiles. A rule refused only for naming the
org column is the exception: it is skipped, the others run, and each fire records why.
Once edited it starts at the hunt's watermark, so the windows it sat out are not read.

Every statement reads only the rows whose ``_org_id`` is one of the tenant ids
the hunt's ``customers`` resolved to (:mod:`~dfe_engine.hunts.customers`), as its
own conjunct beside the window and the rule, so a hunt for one tenant never writes
another's matches. Both name their column through a source alias the rule can't name.
A further conjunct, filled by the runner, leaves out the source rows the rule has
already detected, so a window re-read in the overlap writes no detection twice. A hunt
naming no customer, or one the engine did not resolve, compiles to nothing. A rule whose brackets do not balance, or that reads another
table, is dropped, since either would reach rows past that conjunct. The one table
a rule may read is a lookup database's, which ``hunts.lookup_databases`` lists as
holding no org's rows.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

from scalo.expression import ExpressionError, TranspileError
from scalo.logger import logger

from dfe_engine.clickhouse.quoting import (
    plain_source_name,
    plain_table_name,
    quote_identifier,
)
from dfe_engine.hunts.customers import ORG_LISTS, RuleOrgs, hunt_tenant_ids, orgs_of
from dfe_engine.hunts.hunt_output import (
    UNSEEN_TOKEN,
    WINDOW_TOKEN,
    HuntResultSchema,
    matching_rows,
    row_alias,
)
from dfe_engine.hunts.hunt_spec import HuntStatement
from dfe_engine.hunts.rule_batches import BatchRule
from dfe_engine.hunts.rule_condition import refuse_labels
from dfe_engine.hunts.rule_guard import org_column_refusal, refuse_rule_condition
from dfe_engine.hunts.rule_model import ColumnLookup, transpile_cel
from dfe_engine.hunts.rule_names import RuleNameError, rule_entries, rule_file
from dfe_engine.hunts.rule_rewriter import RuleRewriter, strip_time_placeholder
from dfe_engine.hunts.validator import rule_source
from dfe_engine.settings import MAX_DETECTIONS_PER_RUN
from dfe_engine.sigma.bound_condition import BoundCondition, from_yaml
from dfe_engine.sigma.plain_sql import Column
from dfe_engine.yaml_utils import yaml_load_string

# The summary row's matched_uuid: no source record, so it can never be taken for a match.
NIL_UUID = "00000000-0000-0000-0000-000000000000"

# The count's column names ARE the summary's runtime parameters, so the worker binds
# one to the other without either restating them. MATCHED stays out of the INSERT:
# the count reaches the row inside the summary JSON the worker builds.
MATCHED = "dfe_matched"
SUMMARY = "dfe_summary"

# Source columns the count aggregates over, read inside the subquery the rule runs in.
_COUNT_COLUMNS = ("_timestamp_load", "_timestamp", "_org_id")

# How the summary row fills each column the detection INSERT names. The window
# columns come off the count, so the row sorts beside the detections it stands for.
_SUMMARY_VALUES = {
    "_timestamp": "fromUnixTimestamp64Milli({dfe_last_ts:Int64}, 'UTC')",
    "_timestamp_load": "fromUnixTimestamp64Milli({dfe_last_load:Int64}, 'UTC')",
    "_org_id": "{dfe_org:String}",
    "matched_uuid": f"toUUID('{NIL_UUID}')",
    "rule_id": "{dfe_rule_id:String}",
    "rule_name": "{dfe_rule_name:String}",
    "source_table": "{dfe_source_table:String}",
    "hunt_name": "{dfe_hunt_name:String}",
    "severity": "{dfe_severity:String}",
    "rule_author": "{dfe_rule_author:String}",
    "rule_tags": "{dfe_rule_tags:Array(String)}",
    "_json": f"CAST({{{SUMMARY}:String}}, 'JSON')",
}


def detection_cap(configured: int, ceiling: int) -> int:
    """The cap every compiled rule gets: the configured value, cut to the ceiling.

    Args:
        configured: ``hunts.max_detections_per_run``.
        ceiling: ``hunts.max_detections_per_run_ceiling``.

    Returns:
        The smaller of the two, logged when the ceiling cut it.
    """
    if configured > ceiling:
        logger.warning(
            "hunt detection cap is above its ceiling; using the ceiling",
            max_detections_per_run=configured,
            max_detections_per_run_ceiling=ceiling,
        )
        return ceiling
    return configured


@dataclass(frozen=True, slots=True)
class RuleTables:
    """The table a hunt's rule reads and the table it writes detections to."""

    source_db: str
    source_table: str
    target_db: str
    target_table: str


def rule_tables(
    entry: Mapping[str, Any],
    rule_db: str,
    rule_table: str,
    *,
    hunt_source: str,
    hunt_target: str,
    default_target: str,
    default_database: str,
) -> RuleTables:
    """Where one rule of a hunt reads and writes, as the runner resolves both.

    The source is the entry's ``source_table_name``, else the rule's own table, else
    the hunt's. The target is the entry's ``target_table_name``, else the hunt's, else
    ``default_target``. An unqualified source reads ``default_database``, and an
    unqualified target lands beside its source.

    Args:
        entry: The hunt's entry for the rule.
        rule_db: The rule's stored database.
        rule_table: The rule's stored table.
        hunt_source: The hunt's ``global_source_table_name``.
        hunt_target: The hunt's ``global_target_table_name``.
        default_target: ``db.table`` used when neither the entry nor the hunt names one.
        default_database: The data database.

    Raises:
        ValueError: Why the rule resolves to no source or target the runner can use.
    """
    source = (
        str(entry.get("source_table_name") or "") or rule_source(rule_db, rule_table) or hunt_source
    )
    # The source reaches FROM as text and can arrive straight from the deploy repo.
    try:
        source_db, source_table = plain_source_name(source) if source.strip() else ("", "")
    except ValueError as exc:
        raise ValueError(f"source refused: {exc}") from None
    source_db = source_db or default_database
    if not source_db or not source_table:
        raise ValueError("resolves to no db.table source")
    target = str(entry.get("target_table_name") or "") or hunt_target or default_target
    if not target.strip():
        raise ValueError("resolves to no target table")
    # A hunt YAML can also be committed straight into the deploy repo, so the API's check of
    # the target is not the only gate it passes.
    try:
        target_db, target_table = plain_table_name(target)
    except ValueError as exc:
        raise ValueError(f"target refused: {exc}") from None
    # An unqualified target lands beside its source, never in a guessed database.
    return RuleTables(source_db, source_table, target_db or source_db, target_table)


def detection_clause(payload: dict[str, Any], rewriter: RuleRewriter) -> tuple[str, str, str]:
    """A rule's (where_clause, source_db, source_table).

    The registry stores the WHERE the rewriter already extracted. A hand-authored
    rule YAML that carries only the original SELECT is put through the same
    rewriter here, so a time bound written into the rule cannot fight the window.
    """
    where = strip_time_placeholder(str(payload.get("where_clause") or ""))
    source_db = str(payload.get("source_db") or "")
    source_table = str(payload.get("source_table") or "")
    original_sql = str(payload.get("original_sql") or "")
    if not where and original_sql:
        parsed = rewriter.parse_user_sql(original_sql)
        where = parsed.where_clause.strip()
        source_db = source_db or (parsed.source_db or "")
        source_table = source_table or (parsed.source_table or "")
    return where, source_db, source_table


def _count_sql(source_db: str, source_table: str, where: str, tenant_ids: Sequence[str]) -> str:
    """Every match in the window, plus what the summary row is stamped with.

    The rule runs in the same subquery the INSERT reads, so none of the count's
    aliases is in scope for it. The org is named only when every match shares one,
    because the count spans the hunt's customers.
    """
    matched = matching_rows(
        source_db,
        source_table,
        _COUNT_COLUMNS,
        where,
        WINDOW_TOKEN,
        tenant_ids=tenant_ids,
        unseen_condition=UNSEEN_TOKEN,
    )
    return (
        f"SELECT\n"
        f"    count() AS {MATCHED},\n"
        f"    toUnixTimestamp64Milli(toDateTime64(max(_timestamp), 3)) AS dfe_last_ts,\n"
        f"    toUnixTimestamp64Milli(toDateTime64(max(_timestamp_load), 3)) AS dfe_last_load,\n"
        f"    if(min(_org_id) = max(_org_id), min(_org_id), '') AS dfe_org\n"
        f"FROM {matched}"
    )


def summary_sql(schema: HuntResultSchema, target_db: str, target_table: str) -> str:
    """The one summary row's INSERT. Every value is a bound parameter, never a literal."""
    columns = schema.insert_columns()
    values = ",\n    ".join(_SUMMARY_VALUES[column] for column in columns)
    target = f"{quote_identifier(target_db)}.{quote_identifier(target_table)}"
    return f"INSERT INTO {target}\n    ({', '.join(columns)})\nSELECT\n    {values}"


def compile_hunt_queries(
    definition: dict[str, Any],
    hunt_id: str,
    *,
    rules_dir: str | Path = "",
    default_target: str = "",
    default_database: str = "",
    max_detections: int = MAX_DETECTIONS_PER_RUN,
    lookup_databases: Collection[str] = (),
    columns_of: ColumnLookup | None = None,
    skipped: dict[str, str] | None = None,
    refused: list[str] | None = None,
    batched: list[BatchRule] | None = None,
    missed: dict[str, str] | None = None,
) -> list[HuntStatement]:
    """Compile every rule the hunt names into one capped INSERT ... SELECT each.

    A rule whose file holds a bound condition is put in *batched* instead. In a hunt with
    one, and in one with ``org_lists``, a rule that doesn't compile holds back no other.

    Args:
        definition: The parsed hunt YAML.
        hunt_id: The hunt's identity (its filename stem), stamped on every row.
        rules_dir: Directory of rule YAML files (``hunts.rules_dir``).
        default_target: ``db.table`` used when neither the rule entry nor the hunt
            names a target. The caller resolves it from the data database.
        default_database: Database an unqualified source table is read from, the
            data database. Empty leaves such a rule with no source.
        max_detections: Detection rows each rule may write in one run, already cut
            to the ceiling by :func:`detection_cap`.
        lookup_databases: ``hunts.lookup_databases``, the databases a rule's
            condition may look values up in.
        columns_of: Reads a source table's columns. A rule with a CEL filter and
            no SQL is transpiled again against the source the hunt binds it to, so
            a name that table has no column for reads from ``_json``.
        skipped: Filled with each rule left out for naming the org column, and why.
        refused: Filled with each other rule that did not compile, by name.
        batched: Filled with each rule that can share a statement. None compiles those
            from their ``where_clause`` too.
        missed: Filled with each rule that did not compile and holds back no other, and
            with each one an org can't be read for, and why.

    Returns:
        The statements, in the hunt's own rule order. Empty when any other rule was
        refused, and for a hunt naming no customer or one with no stored tenant ids.

    Raises:
        ValueError: ``max_detections`` is below 1, which would write nothing at all.
    """
    if max_detections < 1:
        raise ValueError(f"max_detections must be at least 1, not {max_detections}")
    entries = rule_entries(definition.get("rules"))
    if not entries:
        return []
    tenant_ids, unresolved = hunt_tenant_ids(definition)
    alone = ORG_LISTS in definition
    if unresolved and not alone:
        logger.error(
            "hunt names customers the engine did not resolve to tenant ids, so it runs nothing",
            hunt_id=hunt_id,
            customers=unresolved,
        )
        return []
    if not tenant_ids and not alone:
        logger.error(
            "hunt names no customers, so it reads no org and runs nothing", hunt_id=hunt_id
        )
        return []
    directory = Path(rules_dir)
    schema = HuntResultSchema()
    rewriter = RuleRewriter()
    hunt_source = str(definition.get("global_source_table_name") or "")
    hunt_target = str(definition.get("global_target_table_name") or "")

    left_out = skipped if skipped is not None else {}
    sharing = batched if batched is not None else []
    not_run = missed if missed is not None else {}
    failed: dict[str, str] = {}
    statements: list[HuntStatement] = []

    def compiled(entry: dict[str, Any], orgs: RuleOrgs) -> HuntStatement | BatchRule:
        """Compile one rule, raising ValueError with what follows the rule's name in the log."""
        nonlocal alone
        rule_name = entry["rule_name"]
        try:
            path = rule_file(directory, rule_name, ".yaml")
        except RuleNameError as exc:
            raise ValueError(f"refused: {exc}") from None
        try:
            payload, bound = _read_rule(path.read_bytes())
        except OSError as exc:
            raise ValueError(f"unreadable: {exc.strerror}") from exc
        except Exception as exc:
            raise ValueError(f"unreadable: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("is not a YAML mapping")

        def tables_of(rule_db: str, rule_table: str) -> RuleTables:
            return rule_tables(
                entry,
                rule_db,
                rule_table,
                hunt_source=hunt_source,
                hunt_target=hunt_target,
                default_target=default_target,
                default_database=default_database,
            )

        display_name = str(payload.get("display_name") or payload.get("name") or rule_name)
        severity = str(payload.get("severity") or "medium")
        author, tags = rule_origin(payload)
        # A rule from elsewhere fails alone, one a person wrote stops its hunt.
        alone = alone or bool(payload.get("origin"))
        if refusal := refuse_labels(display_name, author, tags, severity):
            raise ValueError(f"refused: {refusal}")
        if _of_a_feed(payload) and ORG_LISTS not in definition:
            raise ValueError("refused: a feed's rule runs in the hunt generated for its source")
        if batched is not None and bound is not None:
            for column in bound.fields.values():
                refuse_column(column)
            tables = tables_of(
                str(payload.get("source_db") or ""), str(payload.get("source_table") or "")
            )
            return BatchRule(
                rule_id=rule_name,
                name=display_name,
                severity=severity,
                source=(tables.source_db, tables.source_table),
                target=(tables.target_db, tables.target_table),
                log_source=bound.log_source,
                condition=bound.condition,
                fields=bound.fields,
                tenant_ids=orgs.listed,
                held=orgs.held,
                author=author,
                tags=tags,
                digest=bound.digest,
            )

        where, rule_db, rule_table = detection_clause(payload, rewriter)
        if not where:
            raise ValueError("has no detection logic")
        # A rule YAML can also be committed straight into the deploy repo, so the
        # API's refusal is not the only gate the condition passes.
        refuse(where)
        tables = tables_of(rule_db, rule_table)
        source_db, source_table = tables.source_db, tables.source_table
        target_db, target_table = tables.target_db, tables.target_table

        cel_filter = str(payload.get("cel_filter") or "")
        if columns_of is not None and cel_filter and not payload.get("original_sql"):
            try:
                where = transpile_cel(cel_filter, columns_of(source_db, source_table))
            except (ExpressionError, TranspileError) as exc:
                raise ValueError(f"CEL filter refused: {exc}") from exc
            refuse(where)

        reads = [tenant for tenant in orgs.listed if tenant not in orgs.held]
        insert = schema.build_insert_select(
            target_db=target_db,
            target_table=target_table,
            source_db=source_db,
            source_table=source_table,
            where_clause=where,
            rule_id=rule_name,
            rule_name=display_name,
            hunt_name=hunt_id,
            severity=severity,
            rule_author=author,
            rule_tags=tags,
            timestamp_placeholder=WINDOW_TOKEN,
            tenant_ids=reads,
            unseen_condition=UNSEEN_TOKEN,
        )
        # The runner fills each token wherever it sits, so one in the rule's own text would be filled too.
        if any(insert.count(token) != 1 for token in (WINDOW_TOKEN, UNSEEN_TOKEN)):
            raise ValueError(
                "refused: its text, name or severity holds "
                f"{WINDOW_TOKEN} or {UNSEEN_TOKEN}, which the hunt fills in"
            )
        return HuntStatement(
            sql=f"{insert}\nLIMIT {max_detections}",
            rule_id=rule_name,
            cap=max_detections,
            count_sql=_count_sql(source_db, source_table, where, reads),
            summary_sql=summary_sql(schema, target_db, target_table),
            summary_params={
                "dfe_rule_id": rule_name,
                "dfe_rule_name": display_name,
                "dfe_source_table": source_table,
                "dfe_hunt_name": hunt_id,
                "dfe_severity": severity,
                "dfe_rule_author": author,
                "dfe_rule_tags": list(tags),
            },
            source=(source_db, source_table),
            target=(target_db, target_table),
            tenant_ids=tuple(reads),
            where_clause=where,
            row=row_alias(where),
        )

    def refuse(where: str) -> None:
        refusal = refuse_rule_condition(where, lookup_databases=lookup_databases)
        if refusal == org_column_refusal():
            raise _ReadsOrgColumn(refusal)
        if refusal is not None:
            raise ValueError(f"refused: {refusal}")

    @cache
    def refuse_column(column: Column) -> None:
        """Hold a stored column's SQL to what a rule's own condition may say."""
        for text in filter(None, (column.text, column.missing)):
            if refusal := refuse_rule_condition(text):
                raise ValueError(f"refused: {refusal}")

    for entry in entries:
        rule_name = entry["rule_name"]
        try:
            orgs = orgs_of(definition, entry)
            if orgs.unresolved:
                not_run[rule_name] = (
                    f"the hunt holds no tenant ids for {', '.join(orgs.unresolved)}"
                )
            if orgs.held.issuperset(orgs.listed):
                continue
            rule = compiled(entry, orgs)
        except _ReadsOrgColumn as exc:
            logger.error(f"hunt {hunt_id}: rule '{rule_name}' refused: {exc}")
            left_out[rule_name] = str(exc)
        except ValueError as exc:
            logger.error(f"hunt {hunt_id}: rule '{rule_name}' {exc}")
            failed[rule_name] = str(exc)
        else:
            if isinstance(rule, BatchRule):
                sharing.append(rule)
            else:
                statements.append(rule)
    names = sorted(failed)
    if refused is not None:
        refused += names
    if failed and alone:
        not_run |= failed
    elif failed:
        # Each refusal already logged its own ERROR, and this line names the consequence.
        logger.warning(
            "hunt names rules that did not compile, so it runs none of them until each does",
            hunt_id=hunt_id,
            rules=names,
        )
        return []
    return statements


@lru_cache(maxsize=10_000)
def _read_rule(raw: bytes) -> tuple[Any, BoundCondition | None]:
    """A rule file's mapping and its bound condition, None where its ``where_clause`` runs.

    Kept by content because the YAML of 3,000 rules takes half a minute to parse, and a
    reload finds nearly all of them unchanged.
    """
    payload = yaml_load_string(raw.decode())
    block = payload.pop("bound_condition", None) if isinstance(payload, dict) else None
    if block is None:
        return payload, None
    try:
        return payload, from_yaml(block, str(payload.get("where_clause") or ""))
    except ValueError as exc:
        logger.warning(f"rule '{payload.get('display_name')}' runs by its where_clause: {exc}")
        return payload, None


class _ReadsOrgColumn(ValueError):
    """A rule's condition names the org column, which leaves out that rule alone."""


def _of_a_feed(payload: Mapping[str, Any]) -> bool:
    origin = payload.get("origin")
    return isinstance(origin, dict) and bool(origin.get("feed"))


def rule_origin(payload: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    """Who wrote a rule that came from elsewhere, and its tags, each empty where unsaid."""
    origin = payload.get("origin")
    if not isinstance(origin, dict):
        return "", ()
    tags = origin.get("tags")
    return (
        str(origin.get("author") or ""),
        tuple(map(str, tags)) if isinstance(tags, list) else (),
    )
