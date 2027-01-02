#  Purpose:      Seed the engine-owned source definitions shipped in dfe-schemas
#  License:      BUSL-1.1

"""The sources the engine owns rather than an operator.

`main` fronts the catch-all landing table. Its definition is
authored in dfe-schemas under ``sources/`` and reaches the deployment the way
every other schema resource does, through the image-baked seed tree that
``bootstrap.ensure_storage`` copies into the schemas directory.

The definition carries no ``source`` name. The engine fills it from the landing
table's name in the dfe-schemas manifest, the same name the ClickHouse bootstrap
creates the table under, so the source and the table cannot disagree.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.schema.core_schema import landing_table_name
from dfe_engine.source.models import Source
from dfe_engine.source.registry import SourceNotFoundError, SourceUnreadableError
from dfe_engine.source.site_writes import SourceBoundError
from dfe_engine.yaml_utils import yaml_load

if TYPE_CHECKING:
    from dfe_engine.source.registry import SourceRegistry

SOURCES_SUBDIR = "sources"
"""Where dfe-schemas keeps its source definitions, under the schemas root."""

LANDING_SOURCE_FILE = "main.yaml"
"""The landing table's definition. Its stored name comes from the manifest."""


def shipped_source_files(root: Path) -> dict[str, Path]:
    """The definitions dfe-schemas ships under *root* by source name, bar the landing table's."""
    return {
        path.stem: path
        for path in sorted((root / SOURCES_SUBDIR).glob("*.yaml"))
        if path.name != LANDING_SOURCE_FILE
    }


def _drop_stale_core_sources(registry: SourceRegistry, settings: Any, *, keep: str) -> list[str]:
    """Remove every core source but *keep* and the shipped ones, and the build records it leaves.

    Any other core source fronts a table that is no longer the landing table.
    The ClickHouse table itself is left alone: reclaiming an operator's data is
    not this path's call.
    """
    from dfe_engine.schema.plan import core_schemas_root
    from dfe_engine.source.deployment import SourceDeploymentStore

    kept = {keep, *shipped_source_files(core_schemas_root())}
    store = SourceDeploymentStore.from_settings(settings)
    dropped = []
    for name in registry.core_source_names():
        if name in kept:
            continue
        try:
            stale = registry.get_source(name)
        except SourceNotFoundError:
            continue
        except SourceUnreadableError:
            stale = None
        if stale is not None and stale.resource_type != "core":
            continue
        try:
            registry.delete_source(name, created_by="engine", core_reconcile=True, expect=stale)
        except SourceBoundError as exc:
            logger.warning("old landing source kept", source=name, sites=exc.sites, error=str(exc))
            continue
        except UnreadableResourceError as exc:
            logger.warning("old landing source kept", source=name, error=str(exc))
            continue
        try:
            store.delete_source_records(name)
        except OSError as exc:
            logger.warning("records of a removed core source left", source=name, error=str(exc))
        dropped.append(name)
        logger.info(f"Removed core source {name!r}: no longer the landing table")
    return dropped


def _landing_definition(settings: Any) -> Source | None:
    """The seeded landing definition with its name filled in, or None when absent.

    Absent is expected rather than exceptional: a deployment running an older
    dfe-schemas has no ``sources/`` tree, and the engine carries on without one.
    """
    schemas_dir = settings.schemas.schemas_dir
    if not (schemas_dir):
        return None
    path = Path(schemas_dir) / SOURCES_SUBDIR / LANDING_SOURCE_FILE
    if not (path.is_file()):
        return None

    table = landing_table_name()
    doc = yaml_load(path) or {}
    # resource_type is forced, not read: the whole point of this source is that no
    # API write path may touch it, and a shipped file that omitted the marker would
    # seed an operator-owned source with every gate silently inactive.
    return Source.model_validate(
        {**doc, "display_name": table, "resource_type": "core", "source": table}
    )


def _record_built_and_deployed(source: Source, settings: Any, *, tables_bootstrapped: bool) -> None:
    """Persist the build record, and the deploy record when the table really exists.

    Without them the console reports the landing source as never built and never
    deployed. The deploy record is withheld unless the ClickHouse bootstrap
    confirmed the table, because a deployment with ``bootstrap_tables`` off, or one
    whose ClickHouse was unreachable, has no such table to have deployed to.
    """
    from dfe_engine.schema.core_schema import landing_table_ddl
    from dfe_engine.source.deployment import (
        SchemaDeployResult,
        SourceDeploymentStore,
        ensure_build_artifact,
    )

    store = SourceDeploymentStore.from_settings(settings)
    _, artifact = ensure_build_artifact(
        store,
        source,
        refresh=True,
        schemas_base_dir=settings.schemas.schemas_dir,
        version_id=source.current,
        settings=settings,
    )
    if not (tables_bootstrapped):
        logger.info(
            f"core source {source.source!r} built but not recorded as deployed: the "
            "ClickHouse table bootstrap did not run"
        )
        return

    # The bootstrap's own DDL, not the build path's: the two render the landing
    # table differently, and the record has to say what was actually applied.
    result = SchemaDeployResult(
        applied=True,
        create_table=landing_table_ddl(settings),
        dry_run=False,
        source_name=source.source,
        statements_applied=1,
        version=source.current,
        views=dict(artifact.view_ddls),
    )
    store.save_deploy(result, source)


def _deploy_recorded(source: Source, settings: Any) -> bool:
    """Whether a deploy record holds the source's current version."""
    from dfe_engine.source.deployment import SourceDeploymentStore

    store = SourceDeploymentStore.from_settings(settings)
    return store.load_deploy(source.source, source.current) is not None


def seed_core_sources(
    registry: SourceRegistry, settings: Any, *, tables_bootstrapped: bool = False
) -> list[str]:
    """Adopt the seeded engine-owned definitions into the registry. Return what changed.

    The shipped file is the truth on every start, so a definition updated by an
    engine upgrade reaches a deployment that already stored the old one. Nothing is
    written when the stored source already matches, so an unchanged start makes no
    gitcrud commit. Core means no operator edit is possible, which is what makes
    overwriting safe here and refused everywhere else.

    ``tables_bootstrapped`` says whether the ClickHouse bootstrap confirmed the
    core tables. Without it the source is recorded as built but not as deployed.
    """
    definition = _landing_definition(settings)
    if definition is None:
        logger.info("No seeded source definitions found; skipping core source seeding")
        return []

    # Never claim a name an operator already holds: their source carries edits, a
    # transform and routing this definition does not, and adopting it would both
    # discard those and leave the result un-editable behind the core gate.
    try:
        held = registry.source_exists(definition.source)
        operators = held and not registry.is_core(definition.source)
    except SourceUnreadableError as exc:
        # Such a file says nothing of its owner, so it may be an operator's.
        logger.warning("landing source not seeded, its file is kept", error=str(exc))
        return []
    if operators:
        logger.warning(
            f"Source {definition.source!r} already exists and is not engine-owned, so the "
            "landing definition was not seeded; rename it or the deployment's landing table"
        )
        return []

    stored = None
    if held:
        try:
            stored = registry.get_source(definition.source)
        except SourceUnreadableError as exc:
            logger.warning("landing source seeded over its stored definition", error=str(exc))
    unchanged = stored is not None and stored.to_yaml_dict() == definition.to_yaml_dict()
    if not unchanged:
        registry.save_source(
            definition,
            created_by="engine",
            description=f"source: seed core source {definition.source}",
            core_reconcile=True,
        )
        logger.info(f"Seeded core source {definition.source!r} for the landing table")

    # After the write, never before: a failed write must not leave the deployment
    # with no landing source at all until the next start.
    changed = _drop_stale_core_sources(registry=registry, settings=settings, keep=definition.source)
    if not unchanged:
        changed.append(definition.source)

    try:
        # The table can come up after the start that stored the definition.
        if unchanged and (not tables_bootstrapped or _deploy_recorded(definition, settings)):
            return changed
        _record_built_and_deployed(
            source=definition, settings=settings, tables_bootstrapped=tables_bootstrapped
        )
    except Exception as exc:
        logger.warning(
            f"core source {definition.source!r} seeded, but the console will report it as "
            f"never built: {exc}"
        )
    return changed
