#  Project:      dfe-engine
#  File:         source/view_converge.py
#  Purpose:      Rebuild deployed sources' views when what they render from changes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Bring every deployed source's naming-standard views up to date.

A view's SQL comes from the field maps, the deployment's default standard and the
deployed version's columns, so a new dfe-schemas wheel, an operator's map or a new
default changes it without a source deploy. :func:`converge_source_views` renders
each deployed source again and applies only the views whose SQL differs from the
deploy record, or that the server no longer has.

It runs in the background at start and after a field-map write, under the schema
lease, so one replica applies at a time.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from scalo.logger import logger

from dfe_engine.schema.applier import live_columns
from dfe_engine.schema.derived_registry import derived_reference_root
from dfe_engine.schema.lock import renewed_lease
from dfe_engine.schema.plan import platform_probe
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2, inherited_builder_kwargs
from dfe_engine.source.deployment import (
    SourceDeploymentStore,
    execute_ddl,
    qualify_ddl_statements,
    view_names_held_by_tables,
)
from dfe_engine.source.models import Source
from dfe_engine.source.type_registry import TypeRegistry

# Where the app's lifespan puts the trigger that runs :func:`converge_source_views`.
CONVERGE_ATTRIBUTE = "source_view_converge"


@dataclass
class ViewConvergePass:
    """What one pass did.

    Attributes:
        rebuilt: Each view applied, as ``database.view``.
        errors: Each source or view that failed, which the trigger runs again for.
    """

    rebuilt: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def converge_source_views(
    client: Any,
    *,
    settings: Any,
    load_sources: Callable[[], Iterable[Source]],
    field_maps: Any | None,
) -> ViewConvergePass:
    """Apply each deployed source's views that differ from what it last deployed.

    A source or a view that fails is logged and listed in ``errors``, and the
    others are still applied.

    Args:
        client: A live ClickHouse client.
        settings: The deployment's settings.
        load_sources: Reads the registry's sources once the pass holds the lease.
        field_maps: The field-map registry, or None where the deployment has none.

    Raises:
        SchemaLockBusyError: Another applier held the lease for the whole wait.
        SchemaLeaseLostError: Another applier took the lease mid-pass.
        SchemaLockError: The lease could not be read or written.
    """
    database = settings.clickhouse.effective_data_database
    store = SourceDeploymentStore.from_settings(settings)
    builder = SchemaBuilderV2(
        TypeRegistry.default(),
        schemas_base_dir=settings.schemas.schemas_dir or None,
        derived_base_dir=derived_reference_root(settings),
        field_map_registry=field_maps,
        platform=platform_probe(settings, client).platform,
        **inherited_builder_kwargs(settings),
    )
    outcome = ViewConvergePass()
    with renewed_lease(
        client,
        data_database=database,
        wait_seconds=settings.clickhouse.bootstrap_wait_seconds,
    ) as lease:
        for source in load_sources():
            lease.renew()
            try:
                _converge_source(client, builder, store, source, database, outcome)
            # One source's fault, whatever it is, must not leave the others stale.
            except Exception as exc:
                logger.warning("source views not rebuilt", source=source.source, error=str(exc))
                outcome.errors.append(f"{source.source}: {type(exc).__name__}")
    if outcome.rebuilt:
        logger.info("source views rebuilt", views=outcome.rebuilt)
    return outcome


def _converge_source(
    client: Any,
    builder: SchemaBuilderV2,
    store: SourceDeploymentStore,
    source: Source,
    database: str,
    outcome: ViewConvergePass,
) -> None:
    """Rebuild one source's views and record what was applied."""
    document = store.load_deploy_document(source.source)
    version = document.deployed_version if document is not None else None
    if (
        document is None
        or not version
        or version not in source.versions
        or version not in document.versions
    ):
        return
    views = source.versions[version].views
    live = live_columns(client=client, database=database, table=source.table_name)
    if not views or not live:
        return

    # The columns the version declares that the table holds: a meta schema that moved
    # on since the deploy declares columns a deploy has not added yet.
    declared = builder.load_columns_for_source_version(source, source_version=version)
    columns = [column.name for column in declared if column.name in live]
    record = document.versions[version]
    applied: dict[str, str] = {}
    for view in views:
        try:
            rendered = builder.build_view_ddls(source, [view], table_columns=columns)
            taken = view_names_held_by_tables(client, database, source.table_name, rendered)
            for standard, ddl in rendered.items():
                name = f"{source.table_name}_{standard}"
                if standard in taken:
                    continue
                present = live_columns(client=client, database=database, table=name)
                if record.views.get(standard) == ddl and present:
                    continue
                for statement in qualify_ddl_statements([ddl.strip()], database):
                    execute_ddl(client, statement)
                applied[standard] = ddl
                outcome.rebuilt.append(f"{database}.{name}")
        except Exception as exc:
            label = f"{source.table_name} {view.standard or 'default'}"
            logger.warning("view not rebuilt", view=label, error=str(exc))
            outcome.errors.append(f"{label}: {type(exc).__name__}")
    if applied:
        updated = record.model_copy(update={"views": {**record.views, **applied}})
        store.save_deploy(updated, source, deployed=True)


def request_view_converge(state: Any) -> None:
    """Ask the app's trigger for a pass, and return without waiting for it.

    Args:
        state: The FastAPI ``app.state`` the lifespan put the trigger on. An app that
            never started one rebuilds the views at its next start or deploy.
    """
    trigger = getattr(state, CONVERGE_ATTRIBUTE, None)
    if trigger is not None:
        trigger.request()
