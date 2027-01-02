#  Project:      dfe-engine
#  File:         api/pack_content.py
#  Purpose:      Turn a pack's sources, rules and hunts into deploy-repo docs
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The content this engine installs from a pack, and the apps a pack can need.

A pack's file is the body of the API's own create call. Each kind reads it through that
call's model and runs that call's checks, against a view of the deploy repo that already
holds the rest of the change.
"""

import tempfile
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from fastapi import Request
from pydantic import ValidationError
from scalo.api import ProblemError

from dfe_engine.api.deps import (
    get_hunt_config_registry_optional,
    refuse_unknown_orgs,
    registered_orgs,
    ttl_settings,
)
from dfe_engine.api.feed_writes import refuse_unknown_type
from dfe_engine.api.pack_apps import PackApps
from dfe_engine.api.v1.hunts import (
    HuntCreateRequest,
    _runnable_rules,
    _validate_hunt_config,
    hunt_targets,
)
from dfe_engine.api.v1.rules import RuleCreateRequest, checked_new_rule
from dfe_engine.api.v1.sources import planned_source_schema
from dfe_engine.clickhouse.quoting import plain_source_name
from dfe_engine.feeds.models import Feed, RuleGroup
from dfe_engine.feeds.reach import check_reach
from dfe_engine.feeds.store import FEEDS, GROUPS, read
from dfe_engine.gitcrud.engine import GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.log import read_log
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.gitcrud.staged import StagedCrud
from dfe_engine.hunts.customers import CUSTOMER_TENANT_IDS, hunt_customers
from dfe_engine.hunts.hunt_config_registry import strip_identity_fields_from_yaml
from dfe_engine.hunts.rule_compiler import detection_clause
from dfe_engine.hunts.rule_creation_service import service_from_settings
from dfe_engine.hunts.rule_names import is_feed_rule, is_generated_hunt, rule_entries
from dfe_engine.hunts.rule_registry import rule_to_yaml_dict
from dfe_engine.hunts.rule_rewriter import RuleRewriter
from dfe_engine.hyperdx.engine_sources import CONSOLE_SOURCES
from dfe_engine.names import validate_feed_name
from dfe_engine.orgs.tenant_scope import tenant_ids_by_org
from dfe_engine.packs.change import ContentKind, ContentRefusedError, PackChangeError, Target
from dfe_engine.packs.manifest import PackItem
from dfe_engine.packs.record import Ref
from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2
from dfe_engine.settings import DFESettings
from dfe_engine.source.models import (
    Source,
    SourceVersion,
    SourceWriteRequest,
    _find_plaintext_credential,
    apply_source_write_update,
    source_from_write,
)
from dfe_engine.source.registry import SourceRegistry, SourceRegistryError, stored_source_doc
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, yaml_dump

SOURCES = "sources"
RULES = "rules"
HUNTS = "hunts"


@contextmanager
def _as_refusal(item: PackItem | Ref) -> Generator[None]:
    """Name the object in whatever the engine's own save refuses it with.

    Raises:
        ContentRefusedError: The save's refusal. A backend that didn't answer passes through.
    """
    try:
        yield
    except ContentRefusedError:
        raise
    except ProblemError as exc:
        if exc.status >= 500:
            raise
        raise ContentRefusedError(item, exc.problem.detail or str(exc)) from exc
    except ValidationError as exc:
        reasons = (
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}".removeprefix(": ")
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise ContentRefusedError(item, "; ".join(reasons)) from exc
    # The source registry's refusals, and what a source edit or a hunt check raises.
    except (ValueError, LookupError, SourceRegistryError) as exc:
        raise ContentRefusedError(item, str(exc)) from exc


def _source_ref(reference: Any) -> set[Ref]:
    """Return the source a table reference names, as every source's table has its name."""
    try:
        _, table = plain_source_name(str(reference or "").replace("`", ""))
    except ValueError:
        return set()
    return {(SOURCES, table)}


def _rule_sources(doc: Mapping[str, Any]) -> set[Ref]:
    if is_feed_rule(doc):
        # The pass takes these out once their source is gone, so none holds one back.
        return set()
    return _source_ref(doc.get("source") or detection_clause(dict(doc), RuleRewriter())[2])


class SourceContent:
    """A pack's ``sources/``."""

    name = SOURCES
    # A save through the API drops these labels. Any other is an operator's.
    engine_paths = ("metadata.labels.pack", "metadata.labels.pack_version")

    def __init__(
        self, request: Request, settings: DFESettings, view: StagedCrud, made: str | None
    ) -> None:
        self._request = request
        self._made = made
        self._settings = ttl_settings(request, settings)
        self._registry = SourceRegistry(crud=view)

    def compile(
        self, item: PackItem, stored: dict[str, Any] | None, target: Target
    ) -> dict[str, Any]:
        """Return the source with its working version recorded as the deployed one.

        The commit is what says a source is deployed: the engine creates its table from
        that record.
        """
        with _as_refusal(item):
            write = SourceWriteRequest.model_validate(dict(item.doc))
            _refuse_literal_credential(write)
            pipelines = [write.fetcher, write.external, write.transform]
            refuse_unknown_orgs(
                self._request, [org for p in pipelines if (org := getattr(p, "org", None))]
            )
            if stored is None:
                source = _dated(source_from_write(write, source_name=item.name), self._made)
            else:
                source = _edited(Source.model_validate(stored), write, self._made)
            if SchemaBuilderV2.version_snapshot_has_schema_files(source.versions[source.current]):
                source = source.model_copy(update={"deployed_version": source.current})
            labels = {"pack": target.pack, "pack_version": target.version}
            return stored_source_doc(source.to_yaml_dict(), labels)

    def check(self, item: PackItem, doc: dict[str, Any]) -> None:
        """Run the save's checks, then build the schema the deploy will apply."""
        with _as_refusal(item):
            source = Source.model_validate(doc)
            self._registry.validate_source(source)
            if source.deployed_version is not None and (
                SchemaBuilderV2.version_snapshot_has_schema_files(source.versions[source.current])
            ):
                planned_source_schema(item.name, self._registry, self._settings, source.current)

    def reads(self, name: str, doc: Mapping[str, Any]) -> set[Ref]:
        """Return the sources that take records from this one, as deployed or as edited since.

        Raises:
            ContentRefusedError: It doesn't load as a source, so what it reads isn't known.
        """
        found: set[Ref] = set()
        for version in _live_versions(name, doc):
            if version.fetcher is not None:
                found |= {(SOURCES, route.source) for route in version.fetcher.routes or []}
            for pipeline in (version.external, version.transform):
                if pipeline is not None:
                    found |= {(SOURCES, name) for name in pipeline.allowed_sources}
        return found

    def follow(
        self, name: str, stored: dict[str, Any], was: Sequence[str], target: Target
    ) -> dict[str, Any]:
        """Return *stored*, whose org a parameter sets, unless that is one the install drops.

        Raises:
            ContentRefusedError: An org is dropped and it doesn't load as a source.
            PackChangeError: It brings in the data of an org the install drops.
        """
        dropped = set(was) - set(target.orgs)
        for version in _live_versions(name, stored) if dropped else ():
            for pipeline in (version.fetcher, version.external, version.transform):
                if (org := getattr(pipeline, "org", None)) in dropped:
                    raise PackChangeError(
                        "pack_in_use",
                        f"the source {stored['source']!r} is bound to {org}, which the pack would "
                        "leave: bind it to another org first",
                        [(SOURCES, stored["source"])],
                    )
        return stored


def _live_versions(name: str, doc: Mapping[str, Any]) -> list[SourceVersion]:
    """Return a stored source's version as deployed and as edited since.

    Raises:
        ContentRefusedError: It doesn't load as a source.
    """
    with _as_refusal((SOURCES, name)):
        return list(Source.model_validate(dict(doc)).live_versions())


def _refuse_literal_credential(write: SourceWriteRequest) -> None:
    """Refuse a credential in a transform's environment, which the deploy repo would hold.

    The model itself refuses one in a fetcher's config and a transform's conf.

    Raises:
        ValueError: Naming the variable.
    """
    env = write.transform.env if write.transform is not None else {}
    if held := _find_plaintext_credential(env):
        raise ValueError(
            f"transform.env.{held} holds a literal credential: take it from a parameter "
            "marked secret"
        )


def _dated(source: Source, made: str | None) -> Source:
    """Return *source* with its working version dated *made*, where that is given."""
    if made is None:
        return source
    version = source.versions[source.current].model_copy(update={"date_time": made[:10]})
    return source.model_copy(update={"versions": {**source.versions, source.current: version}})


def _edited(existing: Source, write: SourceWriteRequest, made: str | None) -> Source:
    """Return *existing* holding exactly what *write* says, a field it leaves out cleared.

    A version it changes is dated as :func:`_dated` does.

    Raises:
        ValueError: The write changes what no edit may, such as the source's origin.
    """
    # The edit keeps a field that wasn't sent, so every field is sent.
    whole = SourceWriteRequest.model_validate(
        {name: getattr(write, name) for name in SourceWriteRequest.model_fields}
    )
    updated = _dated(apply_source_write_update(existing, whole), made)
    version = updated.versions[updated.current]
    previous = existing.versions.get(updated.current)
    if previous is not None:
        # The date is when the version last changed, so an unchanged one keeps its date.
        dated = version.model_copy(update={"date_time": previous.date_time})
        version = dated if dated == previous else version
    return updated.model_copy(
        update={
            "description": write.description,
            "from_catalogue_item": write.from_catalogue_item,
            "from_catalogue_intake": write.from_catalogue_intake,
            # A create's default, where it is unset.
            "display_name": source_from_write(write, source_name=existing.source).display_name,
            "versions": {**updated.versions, updated.current: version},
        }
    )


class RuleContent:
    """A pack's ``rules/``."""

    name = RULES
    engine_paths = ("created_at",)

    def __init__(
        self, settings: DFESettings, view: StagedCrud, crud: GitCrud, made: str | None
    ) -> None:
        self._settings = settings
        self._made = made
        self._view = view
        self._sources = SourceRegistry(crud=view)
        self._crud = crud

    def compile(
        self, item: PackItem, stored: dict[str, Any] | None, target: Target
    ) -> dict[str, Any]:
        """Return the rule as a save compiles it, after every check the save runs."""
        del target
        with _as_refusal(item):
            body = RuleCreateRequest.model_validate(dict(item.doc))
            result = checked_new_rule(
                body,
                self._settings,
                self._sources,
                plan=not table_changes(self._crud, self._view, _source_named(body)),
                measure_volume=False,
            )
            doc = rule_to_yaml_dict(result.rule)
        made = stored.get("created_at") if stored is not None else self._made
        if made is not None:
            doc["created_at"] = made
        return doc

    def check(self, item: PackItem, doc: dict[str, Any]) -> None:
        """Do nothing: compiling a rule is what checks it."""

    def reads(self, name: str, doc: Mapping[str, Any]) -> set[Ref]:
        """Return the source a rule names, or the one its table belongs to."""
        return _rule_sources(doc)

    def follow(
        self, name: str, stored: dict[str, Any], was: Sequence[str], target: Target
    ) -> dict[str, Any]:
        """Return *stored*: a rule names no org."""
        del was, target
        return stored


def _source_named(body: RuleCreateRequest) -> str | None:
    """Return the source a rule reads, taken from its SQL where it names none."""
    if body.source or not body.user_sql:
        return body.source
    return RuleRewriter().parse_user_sql(body.user_sql).source_table


class _RuleDirectory(NamedTuple):
    """Rule files on disk, as the hunt checks ask a rule registry for them."""

    directory: Path


def _moved(orgs: Sequence[str], was: Sequence[str], target: Target) -> list[str]:
    """Return the orgs of an edited object without those dropped, and with those added."""
    dropped, added = set(was) - set(target.orgs), set(target.orgs) - set(was)
    kept = [org for org in orgs if org not in dropped]
    # The pack compiles its orgs sorted, and an undone edit has to match that.
    moved = sorted({*kept, *added})
    return moved if moved or target.released else list(target.orgs)


class HuntContent:
    """A pack's ``hunts/``, each reading the orgs the pack is installed for."""

    name = HUNTS
    engine_paths = (CUSTOMER_TENANT_IDS,)

    def __init__(
        self, request: Request, settings: DFESettings, view: StagedCrud, crud: GitCrud
    ) -> None:
        self._request = request
        self._settings = settings
        self._view = view
        self._crud = crud

    def compile(
        self, item: PackItem, stored: dict[str, Any] | None, target: Target
    ) -> dict[str, Any]:
        """Return the hunt for the install's orgs."""
        del stored
        with _as_refusal(item):
            if "customers" in item.doc:
                raise ValueError("a pack's hunt takes its customers from the install")
            body = HuntCreateRequest.model_validate({**item.doc, "customers": list(target.orgs)})
            config = body.to_config_dict(hunt_name=item.name)
        config[CUSTOMER_TENANT_IDS] = tenant_ids_by_org(target.orgs, registered_orgs(self._request))
        return strip_identity_fields_from_yaml(config)

    def check(self, item: PackItem, doc: dict[str, Any]) -> None:
        """Run the checks a hunt's create runs, on the rules as the change leaves them.

        Nothing is written: a results table takes its tenant policy once the hunt is on
        main (``converge_main``).
        """
        with _as_refusal(item), tempfile.TemporaryDirectory() as scratch:
            directory = _RuleDirectory(Path(scratch))
            for entry in rule_entries(doc.get("rules")):
                rule = self._view.find(RULES, entry["rule_name"])
                if rule is None:
                    continue
                yaml_dump(rule, directory.directory / f"{entry['rule_name']}.yaml")
            _validate_hunt_config(doc, self._settings, directory)
            problems = self._run_problems(doc, directory)
            if problems:
                raise ValueError("; ".join(problems))

    def _run_problems(self, doc: dict[str, Any], rules: _RuleDirectory) -> list[str]:
        """Return why the runner couldn't run the hunt, as ClickHouse has its tables now.

        A rule on a table this change makes or alters isn't planned, since ClickHouse
        doesn't have that table yet. Its results table is checked all the same.
        """
        service = service_from_settings(self._settings)
        found = [service.targets_error(hunt_targets(doc, self._settings, rules.directory))]
        for name, where, tables in _runnable_rules(doc, self._settings, rules.directory):
            if table_changes(self._crud, self._view, tables.source_table):
                continue
            errors = service.check_stored(tables.source_db, tables.source_table, where)
            found += [f"rule '{name}': {error.message}" for error in errors]
        return [problem for problem in found if problem]

    def follow(
        self, name: str, stored: dict[str, Any], was: Sequence[str], target: Target
    ) -> dict[str, Any]:
        """Return an edited hunt without the orgs the install dropped, and with those it added.

        A hunt an operator narrowed to orgs that all go reads every org of the install,
        and none once the pack lets go of it.
        """
        del name
        if set(was) == set(target.orgs):
            return stored
        customers = _moved(hunt_customers(stored), was, target)
        ids = tenant_ids_by_org(customers, registered_orgs(self._request))
        return {**stored, "customers": customers, CUSTOMER_TENANT_IDS: ids}

    def reads(self, name: str, doc: Mapping[str, Any]) -> set[Ref]:
        """Return the rules a hunt runs and the source tables it names.

        A generated hunt reads none, as the pass takes out of it what is gone.
        """
        if is_generated_hunt(name, doc):
            return set()
        entries = rule_entries(doc.get("rules"))
        found: set[Ref] = {(RULES, entry["rule_name"]) for entry in entries}
        found |= _source_ref(doc.get("global_source_table_name"))
        for entry in entries:
            found |= _source_ref(entry.get("source_table_name"))
        return found


class FeedContent:
    """A pack's ``feeds/``."""

    name = FEEDS
    engine_paths = ()

    def __init__(self, request: Request, settings: DFESettings) -> None:
        self._request = request
        self._settings = settings

    def compile(
        self, item: PackItem, stored: dict[str, Any] | None, target: Target
    ) -> dict[str, Any]:
        """Return the feed, which is the same for every org."""
        del stored, target
        with _as_refusal(item):
            validate_feed_name(item.name)
            feed = Feed.model_validate(dict(item.doc))
            refuse_unknown_type(self._request, feed.type)
            check_reach(feed, self._settings)
        return feed.to_doc()

    def check(self, item: PackItem, doc: dict[str, Any]) -> None:
        """Nothing a feed names is elsewhere in the deploy repo."""

    def reads(self, name: str, doc: Mapping[str, Any]) -> set[Ref]:
        """Return nothing: a feed stands by itself."""
        return set()

    def follow(
        self, name: str, stored: dict[str, Any], was: Sequence[str], target: Target
    ) -> dict[str, Any]:
        """Return *stored*, which names no org."""
        return stored


class RuleGroupContent:
    """A pack's ``rule_groups/``."""

    name = GROUPS
    engine_paths = ()

    def __init__(self, view: StagedCrud) -> None:
        self._view = view

    def compile(
        self, item: PackItem, stored: dict[str, Any] | None, target: Target
    ) -> dict[str, Any]:
        """Return the group for the install's orgs."""
        del stored
        with _as_refusal(item):
            validate_feed_name(item.name)
            if "orgs" in item.doc:
                raise ValueError("a pack's rule group takes its orgs from the install")
            group = RuleGroup.model_validate({**item.doc, "orgs": list(target.orgs)})
        return group.to_doc()

    def check(self, item: PackItem, doc: dict[str, Any]) -> None:
        """Check the group's feed is there once the change is made."""
        with _as_refusal(item):
            try:
                read(self._view, FEEDS, doc["feed"], Feed)
            except ResourceNotFoundError as exc:
                raise ValueError(f"there is no feed {doc['feed']!r}") from exc

    def reads(self, name: str, doc: Mapping[str, Any]) -> set[Ref]:
        """Return the feed the group picks from."""
        return {(FEEDS, str(doc.get("feed") or ""))}

    def follow(
        self, name: str, stored: dict[str, Any], was: Sequence[str], target: Target
    ) -> dict[str, Any]:
        """Return an edited group without the orgs the install dropped, and with those it added.

        A group an operator narrowed to orgs that all go is for every org of the install,
        and for none once the pack lets go of it.

        Raises:
            ContentRefusedError: It doesn't read as a group.
        """
        if set(was) == set(target.orgs):
            return stored
        with _as_refusal((GROUPS, name)):
            group = RuleGroup.model_validate(stored)
        return {**stored, "orgs": _moved(group.orgs, was, target)}


def results_tables(
    crud: GitCrud, settings: DFESettings, hunts: Iterable[str]
) -> dict[str, tuple[tuple[str, str], ...] | None]:
    """Return each stored hunt's results tables, as ``(database, table)``, None for a damaged one.

    A hunt an operator deleted is left out.
    """
    rules = crud.repo_path / crud.resource_class(RULES).directory
    found: dict[str, tuple[tuple[str, str], ...] | None] = {}
    with crud.reading():
        for name in hunts:
            try:
                found[name] = tuple(hunt_targets(crud.get(HUNTS, name), settings, rules))
            except ResourceNotFoundError:
                continue
            except STORED_YAML_ERRORS:
                found[name] = None
    return found


def follow_hunts(crud: GitCrud, settings: DFESettings, hunts: Iterable[str]) -> list[str]:
    """Do for *hunts* committed past the API what a hunt's save does after its commit.

    Returns:
        One line for each hunt with a results table that has no tenant policy yet.
    """
    fence = service_from_settings(settings).fence_targets
    left = []
    for name, targets in results_tables(crud, settings, hunts).items():
        if targets is None:
            left.append(f"{HUNTS}/{name}: it can't be read")
        elif not fence(targets):
            left.append(f"{HUNTS}/{name}: its results table has no tenant policy yet")
    if (registry := get_hunt_config_registry_optional()) is not None:
        registry.committed_elsewhere()
    return left


def table_changes(crud: GitCrud, view: StagedCrud, source: str | None) -> bool:
    """Whether the staged change makes a source's table, or gives it another shape.

    ClickHouse has the old table, or one an earlier install left, so it can't judge a
    query on the new one.
    """
    if not source:
        return False
    try:
        before = crud.get(SOURCES, source)
        after = view.find(SOURCES, source) or {}
    except ResourceNotFoundError:
        before, after = {}, view.find(SOURCES, source) or {}
    except STORED_YAML_ERRORS:
        return False
    return before.get("deployed_version") != after.get("deployed_version")


@dataclass(frozen=True, slots=True)
class PackContent:
    """The view a change is staged over, and what reads it.

    Attributes:
        kinds: Each kind of content, after the kinds it reads.
        apps: The apps a pack can need.
        has_console: Whether this DFE has a console.
    """

    view: StagedCrud
    kinds: tuple[ContentKind, ...]
    apps: PackApps
    has_console: bool

    def console_sources(self) -> set[str]:
        """Return each source the console has, or is given once its table is made.

        A source on the shared table is given none. One that can't be read may have one.
        """
        registry = SourceRegistry(crud=self.view)
        has_table = SchemaBuilderV2.version_snapshot_has_schema_files
        shared = {
            source.source
            for source in registry.get_all_sources()
            if not any(map(has_table, source.live_versions()))
        }
        return {*registry.stored_names()} - shared | {*CONSOLE_SOURCES}

    def engine_paths(self, ref: Ref) -> tuple[str, ...]:
        """Return the dot-paths of an object that the engine writes by itself."""
        kind, name = ref
        if kind == self.apps.name:
            return self.apps.engine_paths(name)
        return next(content.engine_paths for content in self.kinds if content.name == kind)


def _head_time(crud: GitCrud) -> str | None:
    """Return when main was last written, None before its first commit."""
    entries, _ = read_log(crud, limit=1)
    return datetime.fromtimestamp(entries[0].timestamp, UTC).isoformat() if entries else None


def pack_content(request: Request, crud: GitCrud) -> PackContent:
    """Return what this engine installs a pack with."""
    settings = request.app.state.settings
    # A held change sent again has to be the same bytes to find its own review, so what
    # it makes or changes is dated by main and not by the clock.
    held = WritePosture.from_settings(settings).holds_for_review
    made = _head_time(crud) if held else None
    view = StagedCrud(crud)
    return PackContent(
        view,
        (
            SourceContent(request, settings, view, made),
            RuleContent(settings, view, crud, made),
            HuntContent(request, settings, view, crud),
            FeedContent(request, settings),
            RuleGroupContent(view),
        ),
        PackApps(request, settings, view),
        getattr(request.app.state, "hyperdx_client", None) is not None,
    )
