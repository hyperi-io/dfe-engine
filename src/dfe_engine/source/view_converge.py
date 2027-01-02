#  Project:      dfe-engine
#  File:         source/view_converge.py
#  Purpose:      Keep deployed sources' views in step with what they render from
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Bring every deployed source's naming-standard views up to date.

A view's SQL comes from the field maps, the deployment's default standard and the
columns the deploy applied, so a new dfe-schemas wheel, an operator's map or a new
default changes it without a source deploy. :func:`converge_source_views` renders
each deployed source again, applies the views whose SQL differs from what the deploy
document records or that the server no longer has, and drops the recorded ones the
source no longer renders.

Each source is read, rendered and written inside the turn its deploy takes and under
the schema lease, so a deploy or a delete can't land between the read and the DDL.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from scalo.logger import logger

from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.fieldmap.resolver import resolve_registry_mappings
from dfe_engine.schema.applier import live_columns, live_tables
from dfe_engine.schema.derived_registry import derived_reference_root
from dfe_engine.schema.lock import HeldLease, SchemaLockError, renewed_lease
from dfe_engine.schema.plan import platform_probe
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2, inherited_builder_kwargs
from dfe_engine.source.deployment import (
    SourceDeployDocument,
    SourceDeploymentStore,
    execute_ddl,
    qualify_ddl_statements,
    view_names_held_by_tables,
)
from dfe_engine.source.models import Source, SourceView
from dfe_engine.source.registry import SourceNotFoundError
from dfe_engine.source.type_registry import TypeRegistry

# Where the app's lifespan puts the trigger that runs :func:`converge_source_views`.
CONVERGE_ATTRIBUTE = "source_view_converge"

# Runs one source's work inside the turn a source write takes.
Turn = Callable[[Callable[[], None]], None]


def _without_turn(work: Callable[[], None]) -> None:
    work()


@dataclass
class ViewConvergePass:
    """What one pass did.

    Attributes:
        rebuilt: Each view applied, as ``database.view``.
        dropped: Each view dropped, as ``database.view``.
        skipped: Each view left as it was on purpose, with why.
        errors: Each source or view that failed, which the trigger runs again for.
    """

    rebuilt: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class _Deployed:
    """A source's deployed views, as read inside its turn."""

    source: Source
    version: str
    views: list[SourceView]
    columns: list[str]
    document: SourceDeployDocument


def converge_source_views(
    client: Any,
    *,
    settings: Any,
    registry: Any,
    field_maps: Any | None,
    in_turn: Turn = _without_turn,
) -> ViewConvergePass:
    """Bring each deployed source's views in step with what it renders now.

    A source or a view that fails is logged and listed in ``errors``, and the
    others are still applied. A source with a failure has no view dropped.

    Args:
        client: A live ClickHouse client.
        settings: The deployment's settings.
        registry: The source registry, or None where the deployment has none.
        field_maps: The field-map registry, or None where the deployment has none.
        in_turn: Runs one source's work in the turn a source write takes.

    Raises:
        SchemaLockBusyError: Another applier held the lease for the whole wait.
        SchemaLeaseLostError: Another applier took the lease mid-source.
        SchemaLockError: The lease could not be read or written.
    """
    outcome = ViewConvergePass()
    if registry is None:
        return outcome
    database = settings.clickhouse.effective_data_database
    store = SourceDeploymentStore.from_settings(settings)
    builder: SchemaBuilderV2 | None = None

    def converge_one(name: str) -> None:
        nonlocal builder
        # Read before the lease, so a source with no view asks ClickHouse nothing.
        if _read_views(store, registry, name) is None:
            return
        if builder is None:
            builder = SchemaBuilderV2(
                TypeRegistry.default(),
                schemas_base_dir=settings.schemas.schemas_dir or None,
                derived_base_dir=derived_reference_root(settings),
                field_map_registry=field_maps,
                platform=platform_probe(settings, client).platform,
                **inherited_builder_kwargs(settings),
            )
        with renewed_lease(
            client,
            data_database=database,
            wait_seconds=settings.clickhouse.bootstrap_wait_seconds,
        ) as lease:
            # Read again: an applier on another replica may have held the lease.
            found = _read_views(store, registry, name)
            if found is None:
                return
            deployed = _with_columns(client, builder, database, *found)
            if deployed is not None:
                _converge_source(
                    client, builder, store, deployed, settings, field_maps, lease, outcome
                )

    # Only a source with a deploy record has a view, and listing the records reads no source.
    for name in sorted(path.stem for path in store.deploys_dir.glob("*.yaml")):
        try:
            in_turn(lambda name=name: converge_one(name))
        except SchemaLockError:
            raise
        # One source's fault, whatever it is, must not leave the others stale.
        except Exception as exc:
            logger.warning("source views not rebuilt", source=name, error=str(exc))
            outcome.errors.append(f"{name}: {type(exc).__name__}")
    if outcome.rebuilt or outcome.dropped:
        logger.info("source views rebuilt", views=outcome.rebuilt, dropped=outcome.dropped)
    return outcome


def _read_views(
    store: SourceDeploymentStore, registry: Any, name: str
) -> tuple[Source, str, SourceDeployDocument] | None:
    """The source, its version on the server and its record, or None with no view to see to."""
    document = store.load_deploy_document(name)
    if document is None:
        return None
    # The version whose views are on the server, which a deploy records before it is deployed.
    version = document.views_version or document.deployed_version
    if not version:
        return None
    try:
        source = registry.get_source(name)
    except SourceNotFoundError:
        return None
    if version not in source.versions:
        return None
    if not (source.versions[version].views or document.live_views):
        return None
    return source, version, document


def _with_columns(
    client: Any,
    builder: SchemaBuilderV2,
    database: str,
    source: Source,
    version: str,
    document: SourceDeployDocument,
) -> _Deployed | None:
    """The deployed views with the columns they read, or None where the table is gone."""
    live = live_columns(client=client, database=database, table=source.table_name)
    if not live:
        return None
    # The columns the deploy applied, so a schema file that has moved on since changes
    # no view before a deploy changes the table.
    applied = document.view_columns or [
        column.name
        for column in builder.load_columns_for_source_version(source, source_version=version)
    ]
    columns = [column for column in applied if column in live]
    return _Deployed(source, version, source.versions[version].views, columns, document)


def _views_by_standard(
    deployed: _Deployed, default: str, outcome: ViewConvergePass
) -> tuple[dict[str, SourceView], set[str]]:
    """Each standard's one view, and the standards two views claim."""
    claims: dict[str, list[tuple[int, SourceView]]] = {}
    for index, view in enumerate(deployed.views):
        claims.setdefault(view.standard or default, []).append((index, view))
    single: dict[str, SourceView] = {}
    doubled: set[str] = set()
    for standard, views in claims.items():
        if len(views) == 1:
            single[standard] = views[0][1]
            continue
        doubled.add(standard)
        named = [f"views[{i}] ({v.standard or 'the default'})" for i, v in views]
        logger.warning(
            "two views of one source resolve to one standard, so neither is rebuilt",
            source=deployed.source.source,
            standard=standard,
            views=named,
        )
        outcome.skipped.append(
            f"{deployed.source.table_name}_{standard}: {' and '.join(named)} both claim it"
        )
    return single, doubled


def _converge_source(
    client: Any,
    builder: SchemaBuilderV2,
    store: SourceDeploymentStore,
    deployed: _Deployed,
    settings: Any,
    field_maps: Any | None,
    lease: HeldLease,
    outcome: ViewConvergePass,
) -> None:
    """Rebuild and drop one source's views, and record what the server now holds."""
    database = settings.clickhouse.effective_data_database
    source, recorded = deployed.source, deployed.document.live_views
    default = settings.fieldmap.default_standard
    failures = len(outcome.errors)
    views, doubled = _views_by_standard(deployed, default, outcome)
    wanted: set[str] = set()
    applied: dict[str, str] = {}
    forgotten: list[str] = []
    for standard, view in views.items():
        name = f"{source.table_name}_{standard}"
        try:
            # One with no map renders nothing, which would read as a view to drop.
            if (
                field_maps is not None
                and (view.standard is None or not view.custom_mappings)
                and not resolve_registry_mappings(
                    field_maps, standard, source.source, field_map=view.field_map
                )
            ):
                outcome.errors.append(f"{name}: no field map of {standard!r} is for this source")
            rendered = builder.build_view_ddls(source, [view], table_columns=deployed.columns)
            ddl = rendered.get(standard)
            if ddl is None:
                continue
            wanted.add(standard)
            lease.renew()
            if view_names_held_by_tables(client, database, source.table_name, rendered):
                outcome.skipped.append(f"{database}.{name}: a table has that name")
                if standard in recorded:
                    forgotten.append(standard)
                continue
            present = live_columns(client=client, database=database, table=name)
            if recorded.get(standard) == ddl and present:
                continue
            # Recorded as unfenced first, so a pass that stops short makes and fences it again.
            store.mark_views_unfenced(source, [standard])
            for statement in qualify_ddl_statements([ddl.strip()], database):
                execute_ddl(client, statement)
            applied[standard] = ddl
            outcome.rebuilt.append(f"{database}.{name}")
        except SchemaLockError:
            raise
        except Exception as exc:
            wanted.add(standard)
            label = f"{source.table_name} {standard}"
            logger.warning("view not rebuilt", view=label, error=str(exc))
            outcome.errors.append(f"{label}: {exc}")

    if applied and not _fence(client, database, source, applied):
        outcome.errors.append(f"{source.table_name}: access rules not applied to its views")
        applied = {}

    # A view that failed, or was refused, leaves its predecessors standing until it renders.
    settled = len(outcome.errors) == failures and not doubled
    stale = sorted(set(recorded) - wanted) if settled else []
    for standard in stale:
        name = f"{source.table_name}_{standard}"
        lease.renew()
        held = live_tables(client, database).get(name)
        # A table that took the name since is not the engine's view to drop.
        if held is not None and held.engine == "View":
            execute_ddl(
                client,
                f"DROP VIEW IF EXISTS {quote_identifier(database)}.{quote_identifier(name)}",
            )
            outcome.dropped.append(f"{database}.{name}")

    gone = [*stale, *forgotten]
    if not (applied or gone):
        return
    lease.renew()
    store.save_live_views(source, deployed.version, applied=applied, dropped=gone)
    # The version's deploy record shows the same views the server holds.
    record = deployed.document.versions.get(deployed.version)
    if record is not None:
        shown = {k: v for k, v in {**record.views, **applied}.items() if k not in gone}
        store.save_deploy(record.model_copy(update={"views": shown}), source, deployed=False)


def _fence(client: Any, database: str, source: Source, standards: Iterable[str]) -> bool:
    """Give the views the tenant policy and hunt-rule grant a deploy gives them.

    The fence raises only for a table it was asked for by name, so each view is named.

    Returns:
        False when ClickHouse refused a policy and the deployment isolates tenants.
    """
    from dfe_engine.governance.ch.bootstrap import tenant_isolation_enabled
    from dfe_engine.governance.ch.reconciler import fence_tables

    try:
        fence_tables(
            getattr(client, "_client", client),
            database=database,
            tables=[source.table_name, *(f"{source.table_name}_{s}" for s in standards)],
            with_unfenced=True,
            require_reads=True,
        )
    except Exception as exc:
        logger.warning(
            "Tenant fence not applied after rebuilding views", source=source.source, error=str(exc)
        )
        return not tenant_isolation_enabled()
    return True


def request_view_converge(state: Any) -> None:
    """Ask the app's trigger for a pass, and return without waiting for it.

    Args:
        state: The FastAPI ``app.state`` the lifespan put the trigger on. An app that
            never started one rebuilds the views at its next start or deploy.
    """
    trigger = getattr(state, CONVERGE_ATTRIBUTE, None)
    if trigger is not None:
        trigger.request()
