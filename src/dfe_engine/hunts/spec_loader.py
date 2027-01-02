#  Project:      dfe-engine
#  File:         hunts/spec_loader.py
#  Purpose:      Load gitops hunt YAML defs -> HuntSpec (rate-only in v1)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Load hunt definitions from the gitops config dir into HuntSpec objects.

The pull-based hunt runner ticks over HuntSpec objects. This is the file->model
bridge. Each *.yaml in the hunt dir becomes ONE HuntSpec keyed by its filename stem
(the hunt_id) - filenames are the identity, never an in-file id field (the YAML-1.1
gotcha: 'off'/'yes'/'no' inside YAML coerce to booleans, so identity must not live
there). v1 handles the "rate" schedule mode only. "anchored" hunts are recognised
and skipped (a later phase adds them). One bad file never sinks the whole load.

A hunt states what it runs one of two ways: a direct `query` (pre-compiled, one
statement) or `rules` (rule YAML names), which is what the API writes. Rules are
compiled here, through rule_compiler, so a hunt made in the UI runs without anyone
hand-editing its YAML. A compiled hunt reads only the tenant ids its `customers`
resolved to when the engine wrote it. One naming none fails every fire as
``no_customers``, and one holding a customer with no stored tenant ids as
``unknown_customers``.

A direct `query` is trusted deploy-repo SQL: it is not held to any customer.

Only a compiled rule carries the per-run detection cap. A direct `query` is SQL the
author wrote whole, so no LIMIT can be put into it safely. It runs uncapped, and
the load says so.

A direct `query` is put through the same refusal as a rule's condition: one that
calls a ClickHouse function reading outside the row or sending it to another
service drops its hunt, logged. So does one that is not a single SELECT, or a
single INSERT INTO a table from a SELECT. It runs as a user that may write, so
ClickHouse cannot be asked to refuse either.
"""

import os
from collections.abc import Collection
from pathlib import Path
from typing import Any

from scalo.logger import logger

from dfe_engine.clickhouse.quoting import plain_column_name
from dfe_engine.gitcrud.commit_policy import CommitPolicyError, validate_name
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.hunts.checkpoint import TIMESTAMP_FIELD
from dfe_engine.hunts.customers import ORG_LISTS, hunt_customers, hunt_tenant_ids
from dfe_engine.hunts.delivery import alerts_block
from dfe_engine.hunts.hunt_spec import HuntSpec, HuntStatement, LoadedSpecs
from dfe_engine.hunts.rule_batches import BatchRule, group_rules
from dfe_engine.hunts.rule_compiler import compile_hunt_queries
from dfe_engine.hunts.rule_guard import refuse_direct_query
from dfe_engine.hunts.rule_model import ColumnLookup
from dfe_engine.hunts.rule_names import rule_entries
from dfe_engine.hunts.schedule import parse_interval
from dfe_engine.settings import MAX_DETECTIONS_PER_RUN
from dfe_engine.yaml_utils import yaml_load


def _resolve_schedule_value(definition: dict[str, Any], stem: str) -> str | int | None:
    """Reduce a hunt def's schedule to a single parse_interval() input value.

    Returns the value to feed parse_interval (a duration/cron string, an int, or a
    list-min already reduced to seconds), or None if the hunt must be skipped (an
    anchored schedule - logged here). Prefers the new `schedule` block. Falls back to
    the legacy flat `cron` field (string or list of cron strings -> take the MIN gap
    so we fire at least as often as the tightest schedule).
    """
    schedule = definition.get("schedule")
    if isinstance(schedule, dict):
        mode = schedule.get("mode", "rate")
        if mode != "rate":
            logger.info(f"anchored hunt {stem} skipped (rate-only in v1)")
            return None
        # rate: an explicit interval wins. Else the cron alias.
        if schedule.get("interval") is not None:
            return schedule["interval"]
        return schedule.get("cron")

    # Legacy flat cron: a single string, or a list of cron strings.
    cron = definition.get("cron")
    if isinstance(cron, list):
        # Fire at least as often as the tightest member -> the MIN interval.
        return min(parse_interval(entry) for entry in cron)
    return cron


def interval_seconds_for(definition: dict[str, Any], stem: str = "") -> int | None:
    """The hunt's firing interval in seconds, or None when it has no rate schedule.

    Public so the API can answer "next due" from the SAME cron reading the runner
    schedules by. A second reading of cron would drift from the one that fires.
    """
    value = _resolve_schedule_value(definition, stem)
    if value is None:
        return None
    try:
        interval = parse_interval(value)
    except Exception:
        return None
    return interval if interval > 0 else None


def _timestamp_field(definition: dict[str, Any]) -> str:
    """The hunt's watermark column. `checkpoint_timestamp_field` is the API's name for it.

    Raises:
        ValueError: The definition names something other than one column.
    """
    for key in ("timestamp_field", "checkpoint_timestamp_field"):
        value = definition.get(key)
        if isinstance(value, str) and value.strip():
            return plain_column_name(value.strip())
    return TIMESTAMP_FIELD


def _build_spec(
    definition: dict[str, Any],
    stem: str,
    rules_dir: str | Path,
    default_target: str,
    default_database: str,
    max_detections: int,
    lookup_databases: Collection[str],
    columns_of: ColumnLookup | None = None,
) -> HuntSpec | None:
    """Build one HuntSpec from a parsed hunt def, or None if it must be skipped.

    Skips (returns None) for anchored schedules and non-positive intervals. A
    non-positive interval would divide-by-zero in the phase-offset spread maths.
    Skips a direct ``query`` that calls a function reading outside the row, or
    that is not one SELECT or one INSERT INTO a table from a SELECT.
    """
    enabled = definition.get("enabled", True)
    if not isinstance(enabled, bool):
        # bool("false") is True, so a string here would fire a hunt its author stopped.
        raise ValueError(f"'enabled' must be true or false, got {enabled!r}")

    value = _resolve_schedule_value(definition, stem)
    if value is None:
        return None  # anchored (already logged) or no schedule at all

    interval_seconds = parse_interval(value)
    if interval_seconds <= 0:
        logger.warning(f"skipping hunt {stem}: non-positive interval {interval_seconds}")
        return None

    skipped: dict[str, str] = {}
    refused: list[str] = []
    batched: list[BatchRule] = []
    missed: dict[str, str] = {}
    idle = False
    query = str(definition.get("query", "")).strip()
    if query:
        # A hunt YAML committed straight into the deploy repo never passes the API.
        refusal = refuse_direct_query(query)
        if refusal is not None:
            logger.error(f"skipping hunt {stem}: query refused: {refusal}")
            return None
        logger.info(
            "hunt runs a direct query, so the per-run detection cap does not apply",
            hunt_id=stem,
        )
        queries = [HuntStatement(sql=query)]
        customers = None
        unresolved = []
        tenant_ids: list[str] = []
    else:
        queries = compile_hunt_queries(
            definition,
            stem,
            rules_dir=rules_dir,
            default_target=default_target,
            default_database=default_database,
            max_detections=max_detections,
            lookup_databases=lookup_databases,
            columns_of=columns_of,
            skipped=skipped,
            refused=refused,
            batched=batched,
            missed=missed,
        )
        customers = hunt_customers(definition)
        tenant_ids, unresolved = hunt_tenant_ids(definition)
        if generated := ORG_LISTS in definition:
            # Each of its rules says which of its orgs it can't read.
            unresolved = []
        named = generated or (bool(customers) and bool(rule_entries(definition.get("rules"))))
        idle = named and not any((queries, batched, refused, skipped, unresolved))

    timestamp_field = _timestamp_field(definition)
    return HuntSpec(
        hunt_id=stem,
        interval_seconds=interval_seconds,
        queries=queries,
        batches=group_rules(
            batched, hunt_id=stem, cap=max_detections, timestamp_field=timestamp_field
        ),
        missed_rules=missed,
        idle=idle,
        skipped_rules=skipped,
        refused_rules=refused,
        customers=customers,
        tenant_ids=tenant_ids,
        unresolved_customers=unresolved,
        target_table=str(definition.get("global_target_table_name", definition.get("target", ""))),
        timestamp_field=timestamp_field,
        alerts=alerts_block(definition),
        enabled=enabled,
    )


_MOST_LOADS = 3


class CheckoutMovingError(RuntimeError):
    """The deploy repo moved on each time its hunts loaded, so no one revision was read."""


def hunt_alerts(hunt_dir: str | Path, hunt_id: str) -> dict[str, Any] | None:
    """The hunt's ``alerts`` block as its file has it now, even with the hunt disabled.

    Args:
        hunt_dir: Directory of hunt YAML files (``hunts.hunt_dir``).
        hunt_id: The hunt's filename stem.

    Returns:
        The block, empty where the file has none, or None when the hunt has no file.

    Raises:
        CheckoutMovingError: The checkout is gone, or moved on during both reads, so
            neither the block nor a missing file is the hunt's latest.
        OSError: The file is there and can't be read.
        ValueError: The file isn't a mapping.
        yaml.YAMLError: The file doesn't parse.
    """
    for _ in range(2):
        directory = Path(hunt_dir).resolve()
        found = True
        try:
            definition = yaml_load(directory / f"{hunt_id}.yaml")
        except FileNotFoundError:
            found = False
        # git-sync empties the old checkout only after its link has moved.
        emptied = not found and not _is_whole(directory)
        if emptied or Path(hunt_dir).resolve() != directory:
            continue
        if not found:
            return None
        if not isinstance(definition, dict):
            raise ValueError(f"the file of hunt {hunt_id} is not a mapping")
        return alerts_block(definition)
    raise CheckoutMovingError(f"the hunts directory moved on while {hunt_id} was read")


def _is_whole(hunts: Path) -> bool:
    """Whether *hunts* is there, or gone from a checkout that is."""
    stored = Path(default_registry().get("hunts").directory).parts
    if hunts.is_dir() or hunts.parts[-len(stored) :] != stored:
        return hunts.is_dir()
    # Git keeps no empty directory, so deleting the last hunt takes the directory with it.
    root = hunts.parents[len(stored) - 1]
    return root.is_dir() and any(root.iterdir())


def checkout_of(hunt_dir: str | Path) -> Path:
    """Where *hunt_dir* is now, which git-sync changes with each new revision."""
    return Path(hunt_dir).resolve()


def _one_revision(hunt_dir: str | Path, rules_dir: str | Path) -> tuple[Path, Path]:
    """Both directories in the checkout their common link points to at this moment."""
    hunts, rules = Path(hunt_dir).absolute(), Path(rules_dir).absolute()
    root = Path(os.path.commonpath([hunts, rules]))
    checkout = root.resolve()
    return checkout / hunts.relative_to(root), checkout / rules.relative_to(root)


def load_specs(
    hunt_dir: str | Path,
    *,
    rules_dir: str | Path = "",
    default_target: str = "",
    default_database: str = "",
    max_detections: int = MAX_DETECTIONS_PER_RUN,
    lookup_databases: Collection[str] = (),
    columns_of: ColumnLookup | None = None,
) -> LoadedSpecs:
    """Load every *.yaml hunt def in hunt_dir into HuntSpec objects keyed by hunt_id.

    The hunt_id is the filename STEM (identity is the filename, never an in-file id).
    A missing directory returns an empty dict (logged at debug). Each file is wrapped
    in try/except so one malformed hunt is skipped (logged) without breaking the load
    of the rest. Anchored and non-positive-interval hunts are skipped too, and so is a
    stem gitcrud refuses as a name, because the engine's hunt registry never reads it.

    git-sync moves a link to each new revision and deletes the last. Hunts and rules are
    read from one of them, and read again when the link moved meanwhile.

    Args:
        hunt_dir: Directory of hunt YAML files (``hunts.hunt_dir``).
        rules_dir: Directory of rule YAML files (``hunts.rules_dir``), read when a
            hunt names `rules` instead of carrying a `query`.
        default_target: ``db.table`` a compiled rule writes to when neither the rule
            entry nor the hunt names one.
        default_database: Database a compiled rule's unqualified source table is
            read from (the data database).
        max_detections: Detection rows each compiled rule may write in one run.
        lookup_databases: ``hunts.lookup_databases``, the databases a compiled
            rule's condition may look values up in.
        columns_of: Reads a source table's columns, so a CEL-only rule reads a
            name its source has no column for from ``_json``.

    Raises:
        CheckoutMovingError: The link moved during every load.
        OSError: The hunts directory is there and can't be listed.
    """
    for _ in range(_MOST_LOADS):
        revision = _one_revision(hunt_dir, rules_dir)
        specs = _load_revision(
            *revision,
            default_target=default_target,
            default_database=default_database,
            max_detections=max_detections,
            lookup_databases=lookup_databases,
            columns_of=columns_of,
        )
        if _one_revision(hunt_dir, rules_dir) == revision:
            return specs
        logger.info("the deploy repo moved on while its hunts loaded, so they load again")
    raise CheckoutMovingError("the deploy repo moved on during every load of its hunts")


def _load_revision(
    directory: Path,
    rules_dir: Path,
    *,
    default_target: str,
    default_database: str,
    max_detections: int,
    lookup_databases: Collection[str],
    columns_of: ColumnLookup | None,
) -> LoadedSpecs:
    try:
        # Listed by hand, as glob reads a directory it can't list as an empty one.
        paths = sorted(p for p in directory.iterdir() if p.name.endswith(".yaml"))
    except FileNotFoundError, NotADirectoryError:
        logger.debug(f"hunt dir {directory} does not exist; no specs loaded")
        return LoadedSpecs()

    specs = LoadedSpecs()
    for path in paths:
        stem = path.stem
        try:
            validate_name(stem)
        except CommitPolicyError:
            logger.warning(
                "skipping hunt: the engine's hunt registry refuses its file name, so no "
                "org change would reach its stored tenant ids",
                hunt_id=stem,
            )
            continue
        try:
            definition = yaml_load(path)
            if not isinstance(definition, dict):
                logger.warning(f"skipping hunt {stem}: not a YAML mapping")
                continue
            spec = _build_spec(
                definition,
                stem,
                rules_dir,
                default_target,
                default_database,
                max_detections,
                lookup_databases,
                columns_of,
            )
            if spec is not None and not spec.enabled:
                # Out of the runner's specs: it fires nothing and KEDA stops counting it.
                logger.info("skipping hunt: disabled", hunt_id=stem)
                continue
            if spec is not None:
                specs[stem] = spec
        except OSError as exc:
            logger.warning(f"hunt {stem} unread: {exc}")
            specs.unread.add(stem)
        except Exception as exc:  # one bad file must never break the whole load
            logger.warning(f"skipping hunt {stem}: {exc}")
            continue

    return specs
