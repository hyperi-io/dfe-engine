#  Project:      dfe-engine
#  File:         schema/retention.py
#  Purpose:      Bring every table that follows the default TTL to the default
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Reconcile the tables that follow the deployment default TTL.

Two kinds of table follow it. A core table does when its dfe-schemas definition
names TTL columns and no ``ttl_days``. The schema phase creates it with the
default and refuses a later change as drift, so a change reaches it only through
:func:`reconcile_core_ttls`. A deployed source's table does when its schema
leaves ``ttl_days`` unset, and :func:`reconcile_source_ttls` applies it through
the same :class:`~dfe_engine.schema.applier.SchemaApplier` a deploy uses.

:func:`converge_default_ttl` is the one pass that applies the default. It runs at
start and after every change of the default, under the schema lease it keeps renewed,
and reads the committed value once it holds the lease. The default each reconcile
applies is ``settings.clickhouse.default_ttl_days``, so a caller hands in settings
carrying the effective value (:func:`dfe_engine.gitcrud.retention.effective_settings`).

Pinning the table defaults onto chosen sources moves their deployed tables through
:func:`apply_pinned_defaults`, which uses the same per-table apply as the source pass.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple

from dfe_schemas.clickhouse import parse_engine
from scalo.logger import logger

from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.retention import desired_days, effective_settings, with_default_ttl_days
from dfe_engine.schema.applier import (
    ApplyReport,
    LiveTable,
    ManifestApplier,
    SchemaApplier,
    SchemaApplyError,
    TableChange,
    live_tables,
    read_table,
)
from dfe_engine.schema.derived_registry import derived_reference_root
from dfe_engine.schema.lock import renewed_lease
from dfe_engine.schema.plan import build_plan, platform_probe
from dfe_engine.schema.schema_builder_v2 import SchemaBuildError, SchemaBuilderV2
from dfe_engine.schema.schema_ddl import DDLConfig, DDLGenerationError
from dfe_engine.schema.schema_loader import SchemaLoadError
from dfe_engine.settings import DFESettings
from dfe_engine.source.deployment import SourceDeploymentStore
from dfe_engine.source.models import SchemaColumn, Source
from dfe_engine.source.type_registry import TypeRegistry, TypeRegistryError
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

LiveStatus = Literal["altered", "unchanged", "not_deployed", "failed"]

# A table's engine is fixed when it is created. Changing it means copying the data out.
ENGINE_NEEDS_REBUILD = "needs a table rebuild; applies to new tables only"

# An outcome's reason reaches API callers, so ClickHouse's own text stays in the log.
CLICKHOUSE_REFUSED = "ClickHouse could not be read or refused the change; the engine log has why"

# About 2,700 years, so no table's own retention can equal it.
_PROBE_TTL_DAYS = 1_000_003

# What one source's table can refuse: the build, its types, its DDL or the server.
_TABLE_ERRORS = (
    SchemaApplyError,
    SchemaBuildError,
    SchemaLoadError,
    TypeRegistryError,
    DDLGenerationError,
    ValueError,
)


@dataclass
class RetentionReconcile:
    """What one default-TTL reconcile did."""

    report: ApplyReport = field(default_factory=ApplyReport)
    # "database.table: <live> -> <new>" for each core table whose TTL changed.
    core_altered: list[str] = field(default_factory=list)
    # Deployed sources whose table was reconciled.
    sources_reconciled: int = 0
    # Deployed sources left to their next deploy: table absent, build failed or ClickHouse refused.
    sources_skipped: int = 0
    # "database.table" for each source table the reconcile could not bring to the TTL, for
    # a reason a later pass may clear: ClickHouse refused it, or the source did not build.
    # An absent table is skipped but not listed, because its deploy creates it.
    failed: list[str] = field(default_factory=list)


def _no_step() -> None:
    """The step before each table, for a pass with no lease to extend."""


def default_followers(settings: Any) -> frozenset[str]:
    """Manifest ids of the core tables whose TTL is the deployment default.

    Rendered without a server, under a default no table declares for itself, so a table
    that carries it took it from the default.
    """
    probe = build_plan(settings=with_default_ttl_days(settings, _PROBE_TTL_DAYS))
    return frozenset(
        obj.id
        for obj in probe.tables()
        if obj.kind == "table"
        and (ttl := read_table(obj.statements[0]).ttl) is not None
        and ttl.days == _PROBE_TTL_DAYS
    )


def reconcile_core_ttls(
    client: Any, *, settings: Any, before_table: Callable[[], None] = _no_step
) -> list[str]:
    """Bring each core table that follows the default TTL to it, and change nothing else.

    Args:
        client: A live ClickHouse client.
        settings: Settings carrying the default to apply.
        before_table: Called before each table, so a caller holding the schema lease
            can extend it. Whatever it raises ends the pass.

    Returns:
        ``database.table: <live> -> <new>`` for each table altered. An absent table
        is left for the schema phase to create.

    Raises:
        SchemaApplyError: ClickHouse refused a statement or could not be read.
        SchemaPlanError: The manifest could not be rendered.
    """
    followers = default_followers(settings)
    plan = build_plan(settings=settings, client=client)
    applier = ManifestApplier(client, plan.platform, schemas_version=plan.schemas_version)
    altered: list[str] = []
    for rendered in plan.tables():
        if rendered.id not in followers:
            continue
        before_table()
        move = applier.reconcile_ttl(rendered)
        if move:
            logger.info(f"{rendered.database}.{rendered.name}: default TTL {move} days")
            altered.append(f"{rendered.database}.{rendered.name}: {move}")
    return altered


class TableApply(NamedTuple):
    """One source table brought to a version: the change, and what it was built from."""

    change: TableChange
    columns: list[SchemaColumn]
    config: DDLConfig


class SourceTables:
    """Brings deployed source tables to a source version's columns and TTL.

    One per pass: the probe names the platform once, and :attr:`applier`
    records every change in its report.
    """

    def __init__(self, client: Any, *, settings: Any) -> None:
        self.client = client
        self.database = settings.clickhouse.effective_data_database
        platform = platform_probe(settings, client).platform
        self.applier = SchemaApplier(client, platform)
        # Header defaults are not passed. ensure_table adds any column this build says
        # is missing, and the admin's common-header override is inherited on the next
        # deploy rather than written onto live tables from a retention reconcile.
        self._builder = SchemaBuilderV2(
            TypeRegistry.default(),
            schemas_base_dir=settings.schemas.schemas_dir or None,
            derived_base_dir=derived_reference_root(settings),
            default_engine=settings.clickhouse.default_engine,
            default_ttl_days=settings.clickhouse.default_ttl_days,
            platform=platform,
        )

    def apply(self, source: Source, version: str) -> TableApply:
        """Add the columns *version* says the table lacks, and move its TTL to *version*'s.

        Nothing is dropped or retyped, and the engine is left as created.

        Raises:
            SchemaApplyError: ClickHouse refused a statement or could not be read.
            SchemaBuildError: The version does not build.
            SchemaLoadError: A schema file the version names does not load.
            TypeRegistryError: A column's type is not in the type registry.
            DDLGenerationError: A name or declaration cannot be rendered as DDL.
        """
        # Built here, not read from the stored artefact: that keeps no columns, and
        # the TTL cannot be placed without the column it is declared over.
        result = self._builder.build_for_source_version(source, source_version=version)
        cfg = self._builder.build_ddl_config_for_version(source, version)
        change = self.applier.ensure_table(self.database, source.table_name, result.columns, cfg)
        return TableApply(change=change, columns=result.columns, config=cfg)

    def header_nullability_kept(
        self, source: Source, version: str, columns: list[SchemaColumn]
    ) -> tuple[str, ...]:
        """Header columns on the table whose nullability differs from *version*'s header.

        Raises:
            SchemaApplyError: ClickHouse could not be read.
            SchemaBuildError: The header profile does not load.
            TypeRegistryError: A header column's type is not in the type registry.
        """
        profile = self._builder.load_profile_for_snapshot(source.source, source.versions[version])
        names = {col.name for col in profile}
        header = [col for col in columns if col.name in names]
        return self.applier.nullability_mismatches(self.database, source.table_name, header)


def reconcile_source_ttls(
    client: Any,
    *,
    settings: Any,
    sources: Iterable[Source],
    before_table: Callable[[], None] = _no_step,
) -> RetentionReconcile:
    """Apply every deployed source's table under the deployment default TTL.

    One source failing is logged, counted as skipped and listed in ``failed``, so a
    later pass runs again for it. It never stops the rest.

    *before_table* is called before each table, so a caller holding the schema lease
    can extend it. Whatever it raises ends the pass.
    """
    tables = SourceTables(client, settings=settings)
    database = tables.database
    outcome = RetentionReconcile(report=tables.applier.report)
    store = SourceDeploymentStore.from_settings(settings)
    for source in sources:
        # reconcile_core_ttls and the schema phase own the engine's own tables.
        if source.resource_type == "core":
            continue
        table = source.table_name
        try:
            doc = store.load_deploy_document(source.source)
        except (OSError, *STORED_YAML_ERRORS) as exc:
            logger.warning(f"{database}.{table}: deploy record unreadable, TTL not applied: {exc}")
            outcome.sources_skipped += 1
            outcome.failed.append(f"{database}.{table}")
            continue
        version = doc.deployed_version if doc is not None else None
        if not (version) or (version not in source.versions):
            continue
        before_table()
        try:
            if not (tables.applier.table_exists(database, table)):
                logger.warning(f"{database}.{table}: absent, TTL left to the next deploy")
                outcome.sources_skipped += 1
                continue
            tables.apply(source, version)
        except _TABLE_ERRORS as exc:
            logger.warning(f"{database}.{table}: TTL left to the next deploy: {exc}")
            outcome.sources_skipped += 1
            outcome.failed.append(f"{database}.{table}")
            continue
        outcome.sources_reconciled += 1
    return outcome


def reconcile_default_ttl(
    client: Any,
    *,
    settings: Any,
    sources: Iterable[Source],
    before_table: Callable[[], None] = _no_step,
) -> RetentionReconcile:
    """Bring every table that follows the default TTL to it: the core tables, then the sources.

    Raises:
        SchemaApplyError: ClickHouse refused a core-table statement or could not be read.
        SchemaPlanError: The manifest could not be rendered.
    """
    core_altered = reconcile_core_ttls(client, settings=settings, before_table=before_table)
    outcome = reconcile_source_ttls(
        client, settings=settings, sources=sources, before_table=before_table
    )
    outcome.core_altered = core_altered
    return outcome


@dataclass(frozen=True, slots=True)
class ConvergePass:
    """What one pass of :func:`converge_default_ttl` did.

    Attributes:
        days: The TTL the pass applied, 0 for none.
        outcome: What the core and source reconciles did.
        renewals: How many times the pass extended the schema lease.
    """

    days: int
    outcome: RetentionReconcile
    renewals: int

    @property
    def errors(self) -> list[str]:
        """The source tables the pass could not bring to the TTL, which the loop runs again to clear."""
        return list(self.outcome.failed)


def converge_default_ttl(
    client: Any,
    *,
    settings: DFESettings,
    crud: GitCrud | None,
    load_sources: Callable[[], Iterable[Source]],
) -> ConvergePass:
    """Bring every table that follows the default TTL to the committed desired value.

    The pass holds the schema lease and extends it before each table and after the
    last, so a pass longer than one lease stays the only applier, and one that lost the
    lease runs again. It reads the desired value and the
    sources once it holds the lease, so a pass that waited behind another applier
    applies what is committed at its turn, never what was committed when it asked.
    Every table is compared with its live TTL, so a pass converges whatever an
    earlier one left half done.

    Args:
        client: A live ClickHouse client.
        settings: The deployment's settings.
        crud: The deploy repo holding the override, or None without gitops.
        load_sources: Reads the registry's sources when the pass has the lease.

    Returns:
        What the pass did. A source table it could not bring to the TTL is in ``errors``.

    Raises:
        RetentionUnreadable: The override cannot be read as a TTL. No table is altered.
        SchemaLockBusyError: Another applier held the lease for the whole wait.
        SchemaLeaseLostError: Another applier took the lease mid-pass.
        SchemaLockError: The lease could not be read or written.
        SchemaApplyError: ClickHouse refused a core-table statement or could not be read.
        SchemaPlanError: The manifest could not be rendered.
    """
    with renewed_lease(
        client,
        data_database=settings.clickhouse.effective_data_database,
        wait_seconds=settings.clickhouse.bootstrap_wait_seconds,
    ) as lease:
        days = desired_days(crud, settings)
        outcome = reconcile_default_ttl(
            client,
            settings=with_default_ttl_days(effective_settings(settings, crud), days),
            sources=load_sources(),
            before_table=lease.renew,
        )
        # A table that outlasts the lease is only noticed at the next renewal, so the last one is checked here.
        lease.renew()
    logger.info(
        "default TTL applied",
        days=days,
        core_altered=len(outcome.core_altered),
        source_tables_altered=sum(1 for t in outcome.report.tables if t.action == "altered"),
        sources_reconciled=outcome.sources_reconciled,
        sources_skipped=outcome.sources_skipped,
        failed=len(outcome.failed),
        lease_renewals=lease.renewals,
    )
    return ConvergePass(days=days, outcome=outcome, renewals=lease.renewals)


# Where the app's lifespan puts the trigger that runs :func:`converge_default_ttl`.
CONVERGE_ATTRIBUTE = "retention_converge"


def request_converge(state: Any) -> None:
    """Ask the app's trigger for a convergence pass, and return without waiting for it.

    Args:
        state: The FastAPI ``app.state`` the lifespan put the trigger on. An app that
            never started one keeps the stored value, and its next start applies it.
    """
    trigger = getattr(state, CONVERGE_ATTRIBUTE, None)
    if trigger is None:
        logger.warning(
            "default TTL stored but no pass runs in this process; the next start applies it"
        )
        return
    trigger.request()


@dataclass(frozen=True, slots=True)
class FieldNotApplied:
    """A pinned value the deployed table did not take, and why."""

    field: str
    reason: str


@dataclass(frozen=True, slots=True)
class SourceLiveOutcome:
    """What bringing one source's deployed table to its pinned defaults did.

    Attributes:
        source: The source name.
        status: ``altered`` or ``unchanged`` once the table was reconciled;
            ``not_deployed`` when no table runs the pinned version. ``failed`` when
            ClickHouse or the build refused.
        table: ``database.table``; empty when the source has never been deployed.
        ttl: The TTL move in days, such as ``90 -> 91``. Empty when it did not move.
        columns_added: Columns the table gained.
        not_applied: Pinned values the table did not take.
        reason: Why nothing reached the table, for ``not_deployed`` and ``failed``.
    """

    source: str
    status: LiveStatus
    table: str = ""
    ttl: str = ""
    columns_added: tuple[str, ...] = ()
    not_applied: tuple[FieldNotApplied, ...] = ()
    reason: str = ""


def apply_pinned_defaults(
    connect: Callable[[], Any], *, settings: Any, sources: list[Source]
) -> list[SourceLiveOutcome]:
    """Bring each source's deployed table to the TTL and header its current version pins.

    Only a source whose current version is the deployed one has a table running
    those pins. Its table gains the columns the version adds and moves to the
    version's TTL. The engine stays as created and existing columns keep their
    type, so each outcome names what the table did not take. *connect* is called
    only when some source has such a table.

    No source raises: the pins are committed before this runs, so one table
    failing must not hide what happened to the others.

    Returns:
        One outcome per source, in the order given.
    """
    database = settings.clickhouse.effective_data_database
    outcomes: dict[str, SourceLiveOutcome] = {}
    deployed: list[Source] = []
    for source in sources:
        if source.deployed_version is None:
            outcomes[source.source] = SourceLiveOutcome(
                source=source.source,
                status="not_deployed",
                reason="never deployed; its table is created with these values",
            )
        elif source.deployed_version != source.current:
            outcomes[source.source] = SourceLiveOutcome(
                source=source.source,
                status="not_deployed",
                table=f"{database}.{source.table_name}",
                reason=(
                    f"version {source.current} carries these values and version "
                    f"{source.deployed_version} is deployed; deploying {source.current} "
                    "applies them"
                ),
            )
        else:
            deployed.append(source)
    if deployed:
        for outcome in _apply_deployed(connect, settings=settings, sources=deployed):
            outcomes[outcome.source] = outcome
    return [outcomes[source.source] for source in sources]


def _apply_deployed(
    connect: Callable[[], Any], *, settings: Any, sources: list[Source]
) -> list[SourceLiveOutcome]:
    database = settings.clickhouse.effective_data_database
    try:
        tables = SourceTables(connect(), settings=settings)
        before = live_tables(tables.client, database)
    # The pins are committed, so a ClickHouse that cannot be reached is reported per source.
    except Exception as exc:
        logger.warning(f"table defaults not applied to the deployed tables: {exc}")
        return [
            SourceLiveOutcome(
                source=source.source,
                status="failed",
                table=f"{database}.{source.table_name}",
                reason=CLICKHOUSE_REFUSED,
            )
            for source in sources
        ]
    return [_apply_one(tables, source, before.get(source.table_name)) for source in sources]


def _apply_one(tables: SourceTables, source: Source, live: LiveTable | None) -> SourceLiveOutcome:
    target = f"{tables.database}.{source.table_name}"
    if live is None:
        return SourceLiveOutcome(
            source=source.source,
            status="not_deployed",
            table=target,
            reason="the table is not in ClickHouse; the next deploy creates it with these values",
        )
    try:
        applied = tables.apply(source, source.current)
        kept = tables.header_nullability_kept(source, source.current, applied.columns)
    except _TABLE_ERRORS as exc:
        logger.warning(f"{target}: table defaults not applied: {exc}")
        # The build, type and DDL errors are about the source's own schema. The server's is not.
        reason = CLICKHOUSE_REFUSED if isinstance(exc, SchemaApplyError) else str(exc)
        return SourceLiveOutcome(source=source.source, status="failed", table=target, reason=reason)
    not_applied: list[FieldNotApplied] = []
    if live.variant != parse_engine(applied.config.engine).variant:
        not_applied.append(FieldNotApplied("engine", ENGINE_NEEDS_REBUILD))
    if kept:
        not_applied.append(
            FieldNotApplied(
                "common_header_version",
                f"existing columns keep their nullability: {', '.join(kept)}",
            )
        )
    return SourceLiveOutcome(
        source=source.source,
        status="altered" if applied.change.action == "altered" else "unchanged",
        table=target,
        ttl=applied.change.ttl,
        columns_added=applied.change.columns_added,
        not_applied=tuple(not_applied),
    )
