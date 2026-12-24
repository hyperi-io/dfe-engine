#  Project:      dfe-engine
#  File:         api/e2e/seed/sources.py
#  Purpose:      Source-definition seeder primitives for e2e-server
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Source seeding. Public methods are the scripts. Privates are reusable."""

from __future__ import annotations

from typing import TYPE_CHECKING

from scalo.logger import logger

from dfe_engine.api.e2e.seed.base import Seed
from dfe_engine.source.models import (
    SourceFetcher,
    SourceHeader,
    SourceMatch,
    SourceSchema,
    SourceTransform,
    SourceWriteRequest,
    TransformProgram,
)
from dfe_engine.source.registry import SourceNotFoundError

SEED_SOURCE_NAME = "seedsource"
"""The source every app-management seed binds to. Siblings key their instances off it.

Deliberately hyphen-free as well as underscore-free: a hyphen is legal in a source
name but not yet quoted in a ClickHouse identifier position, so a hyphenated fixture
would break the moment a spec asked the API to render this source's DDL.
"""

SEED_FETCHER_SOURCE_NAME = "seedfetch"
"""A fetcher-based source: the engine deploys a fetcher instance named for it."""

SEED_ACTOR = "e2e-seed"
"""Commit attribution for every deploy-repo write a seeder makes."""

if TYPE_CHECKING:
    from dfe_engine.gitcrud import GitCrud
    from dfe_engine.settings import DFESettings

SEARCHABLE_COLUMNS_SOURCE = "searchable-columns"
"""The one deployed source ``seed_searchable_source_columns`` writes."""


def searchable_source_names() -> list[str]:
    """Source names ``seed_searchable_sources`` writes."""
    return [f"searchable-source-{num}" for num in range(50)]


def searchable_default_names() -> list[str]:
    """Source names ``seed_searchable_system_defaults`` writes."""
    return [f"searchable-default-{num}" for num in range(50)]


def _ttl_that_drifts(settings: DFESettings | None, crud: GitCrud | None) -> int:
    """A retention the drift list will show, whatever the deployment default is.

    With no settings the seed cannot read the default, so it stores one day.
    """
    if settings is None:
        return 1
    from dfe_engine.gitcrud.retention import resolve_state

    effective = resolve_state(crud, settings).effective
    return 0 if effective != 0 else 1


# A bare dotted path: the receiver splits the field on '.' and walks the raw
# payload, so a '_json.' prefix is read as a first segment that no record has.
_MATCH_FIELD = "tags.collector.type"
# A public-registry family: it needs no credentials, so the stanza is inert data.
_FETCHER_TYPE = "crates_io"
_FETCHER_CONFIG = {"crates": ["dfe-fetcher"], "interval_secs": 3600}
# Deploy refuses an own-topic source with no schema, and the console hides Processing without one.
_META_SCHEMA = "meta/syslog"


class Sources(Seed):
    """Create or reset source definitions in the source registry."""

    def seed_source(self, name: str = SEED_SOURCE_NAME) -> bool:
        """Seed a deployed receiver-based source with the match rule the routing compiles from.

        It names the vrl transform, so the vrl instance :meth:`Apps.seed_source_apps`
        writes for it is the one the engine itself derives for a deployed source.

        Returns True when created, False when it was already defined.
        """
        program = TransformProgram(
            name=f"{name}.vrl",
            content=f'# Seeded transform program.\n.dfe_seeded = true\n.dfe_source = "{name}"\n',
        )
        return self._ensure_deployed_source(
            name, transform=SourceTransform(engine="vrl", programs=[program])
        )

    def seed_fetcher_source(self, name: str = SEED_FETCHER_SOURCE_NAME) -> bool:
        """Seed a deployed fetcher-based source, so its fetcher instance is due.

        Returns True when created.
        """
        return self._ensure_deployed_source(name, fetched=True)

    def _ensure_deployed_source(
        self,
        name: str,
        *,
        fetched: bool = False,
        transform: SourceTransform | None = None,
        display_name: str = "Seed Source",
    ) -> bool:
        """Create the source on its own table and mark its first version deployed.

        The deploy route marks the version once its DDL has applied, and no seed
        reaches ClickHouse, so the seed marks it through the same registry call.
        It also creates the source's topics where the deployment manages them, as
        the route does, so a transform instance seeded for it has a topic to read.

        Returns True when created.
        """
        created = self._ensure_source(
            name,
            fetched=fetched,
            meta_schema=_META_SCHEMA,
            transform=transform,
            display_name=display_name,
        )
        if created:
            registry = self._require_source_registry()
            registry.set_deployed_version(
                name,
                registry.get_source(name).current,
                created_by=SEED_ACTOR,
                description=f"e2e: deploy {name}",
            )
            self._ensure_topics(name)
        return created

    def _ensure_topics(self, name: str) -> None:
        """Create the deployed source's topics when the deployment manages them.

        A broker that cannot be reached is logged and left: the seed runs on stacks
        whose broker comes up after the engine, and the next real deploy of the
        source ensures them again.
        """
        settings = self._settings
        if settings is None:
            return
        from dfe_engine.kafka.topics import (
            build_admin,
            deployment_topic_config,
            ensure_topics,
            source_replication_factor,
            source_topic_specs,
            topics_managed,
        )

        if not topics_managed(settings):
            return
        source = self._require_source_registry().get_source(name)
        try:
            admin = build_admin(settings=settings)
            specs = source_topic_specs(
                source,
                partitions=settings.kafka.topic_partitions,
                replication_factor=source_replication_factor(settings, admin=admin),
                config=deployment_topic_config(settings),
                version_id=source.deployed_version,
            )
            outcome = ensure_topics(specs, admin=admin, settings=settings)
        except Exception as exc:
            logger.warning("e2e seed: topics not ensured", source=name, error=str(exc))
            return
        if outcome.failed:
            logger.warning("e2e seed: topics not created", source=name, failed=outcome.failed)

    def seed_transform_source(self, name: str, engine: str, variant: str | None = None) -> bool:
        """Seed a deployed receiver-based source whose processing step is *engine*.

        One per transform app, so a spec can assert the three side by side rather
        than the single vrl instance the other seeds share.
        """
        return self._ensure_deployed_source(
            name,
            display_name=f"Filebeat {engine}",
            transform=SourceTransform(engine=engine, variant=variant),
        )

    def delete_all(self) -> None:
        """Clear every operator source definition. A no-op when no registry is configured.

        Engine-owned sources are left in place: they are not seeded state, the
        registry refuses to delete them, and the next start would render them
        back regardless.
        """
        registry = self._source_registry
        if registry is None:
            return
        for entry in registry.list_sources():
            if entry.get("resource_type") == "core":
                continue
            registry.delete_source(str(entry["source"]), created_by=SEED_ACTOR)

    def seed_undeployed_source(self) -> bool:
        """Seed a source that is not deployed.

        Returns True when created.
        """
        return self._ensure_source(
            name="undeployedsource",
            fetched=False,
            meta_schema=None,
            transform=None,
            display_name="Undeployed Source",
        )

    def seed_searchable_sources(self) -> bool:
        """Create fifty undeployed sources the list can search by name, label, or description.

        Returns True when any were written, False when all fifty were already there.
        They stay undeployed: a deployed source joins routing and gets topics, and
        these exist so the sources page has rows to filter. ``reset_all`` removes
        them with the other operator sources.
        """
        changed = False
        for num, name in enumerate(searchable_source_names()):
            changed |= self._ensure_source(
                name,
                fetched=False,
                meta_schema=None,
                transform=None,
                display_name=f"Searchable Source {num}",
                description=f"Searchable source {num}.",
            )
        return changed

    def seed_searchable_source_columns(self) -> bool:
        """Seed one deployed source whose meta schema gives it columns to search.

        The columns page lists a source's columns only once the source names a
        meta schema and is deployed. This one names ``meta/syslog``, which
        carries many columns, and is marked deployed the same way a real deploy
        is. Returns True when created, False when it was already there.
        ``reset_all`` removes it with the other operator sources.
        """
        return self._ensure_deployed_source(
            SEARCHABLE_COLUMNS_SOURCE,
            display_name="Searchable Columns",
        )

    def seed_searchable_system_defaults(self) -> bool:
        """Seed fifty undeployed sources the defaults drift list can search.

        A source is drift when it stores a retention, header or engine other than
        the deployment default. Each of these stores a retention that differs from
        that default, and stays undeployed so listing the drift does not read
        ClickHouse for them. Returns True when any were written, False when all
        fifty were already there. ``reset_all`` removes them with the other
        operator sources.
        """
        ttl_days = _ttl_that_drifts(self._settings, self._gitcrud)
        changed = False
        for num, name in enumerate(searchable_default_names()):
            changed |= self._ensure_source(
                name,
                fetched=False,
                meta_schema=None,
                transform=None,
                display_name=f"Searchable Default {num}",
                description=f"Searchable default {num}.",
                ttl_days=ttl_days,
            )
        return changed

    def _ensure_source(
        self,
        name: str,
        *,
        fetched: bool = False,
        meta_schema: str | None = None,
        transform: SourceTransform | None = None,
        display_name: str = "Seed Source",
        description: str = "Playwright fixture source.",
        ttl_days: int | None = None,
    ) -> bool:
        """Create the source when absent, and reconcile an existing one's display name.

        The version tree is left alone -- only ``display_name`` is written back,
        because it sits beside ``versions`` rather than inside a snapshot.

        A source carries a version tree, and rewriting one would bump versions on
        every call, so this is create-once rather than the reset the account and
        organisation seeders do.
        """
        registry = self._require_source_registry()
        try:
            existing = registry.get_source(name)
        except SourceNotFoundError:
            pass
        else:
            # display_name sits beside ``versions``, not inside the snapshot, so
            # reconciling it here costs no version bump.
            if existing.display_name != display_name:
                registry.save_source(
                    existing.model_copy(update={"display_name": display_name}),
                    created_by=SEED_ACTOR,
                    description=f"e2e: reconcile display name for {name}",
                )
            return False
        registry.create_source_from_write(
            SourceWriteRequest(
                source=name,
                display_name=display_name,
                description=description,
                match=None
                if fetched
                else SourceMatch(field=_MATCH_FIELD, operator="equals", value=name),
                fetcher=SourceFetcher(source_type=_FETCHER_TYPE, config=dict(_FETCHER_CONFIG))
                if fetched
                else None,
                header=SourceHeader(),
                schema_config=SourceSchema(meta_schema=meta_schema, ttl_days=ttl_days),
                transform=transform,
            ),
            created_by=SEED_ACTOR,
            description=f"e2e: seed source {name}",
        )
        return True
