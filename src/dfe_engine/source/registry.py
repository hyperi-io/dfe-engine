"""Source Registry -- CRUD management for Source definitions.

Two interchangeable backends behind one registry surface:

- **gitcrud** (preferred): the all-in-one source YAML IS the gitcrud doc in the
  deploy repo's ``config/sources/`` (ResourceClass ``sources``). Every mutation
  is one git commit. The stored doc carries the universal gitcrud ``metadata``
  block. Pass ``crud=GitCrud(...)`` to select it.
- **DirectoryConfigStore** (standalone): a plain YAML directory as SSoT,
  mirroring the ServiceConfigRegistry pattern. Used when no gitops deploy repo
  is configured.

Each file is named ``{source_name}.yaml`` and contains the full
Source definition as a YAML document (API payload = exchange file = stored doc).

Usage:
    from dfe_engine.source.registry import SourceRegistry

    registry = SourceRegistry(sources_directory="/etc/dfe/sources")
    source = registry.get_source("filebeat")
    registry.save_source(Source(...))
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from scalo.config import DirectoryConfigStore
from scalo.logger import logger

from dfe_engine.core_resources.yaml_resource_type import (
    CORE_RESOURCE_MUTATION_MESSAGE,
    config_is_core,
)
from dfe_engine.gitcrud.commit_policy import CommitPolicyError
from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.gitcrud.routing import (
    GovernedWrites,
    ReviewRouting,
    WriteOutcome,
    WritePosture,
)
from dfe_engine.gitops.repo import GitopsPathEscapeError
from dfe_engine.source.alignment import MixedConnectorTypesError, require_one_type
from dfe_engine.source.engine_registry import InvalidEngineError
from dfe_engine.source.models import (
    DEFAULT_LANDING_LABEL,
    RULELESS_OPERATORS,
    CompatBinding,
    Source,
    SourceVersion,
    SourceWriteRequest,
    apply_source_write_update,
    draft_build_version_to_invalidate,
    engine_registry,
    source_from_write,
)
from dfe_engine.source.site_writes import (
    reads_alike,
    refuse_added_trouble,
    refuse_bound_delete,
    refuse_unread_sites,
)
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, yaml_dump, yaml_load

if TYPE_CHECKING:
    from scalo.rules import RuleDiagnostic

    from dfe_engine.gitcrud.engine import GitCrud
    from dfe_engine.ingest.models import CompatProfile, IngestRules
    from dfe_engine.ingest.store import IngestStore
    from dfe_engine.source.deployment import SourceDeploymentStore

_SOURCES_CLASS = "sources"

# How many failed fields an unreadable source names, so one broken document can't flood a log line.
_UNREADABLE_REASONS = 5
_NOT_YAML = "the file is not a YAML mapping, so fix or remove it in the deploy repo"


class SourceRegistryError(Exception):
    """Base exception for source registry errors."""


class SourceNotFoundError(SourceRegistryError):
    """Source not found in the registry."""


class SourceUnreadableError(SourceRegistryError, ValueError):
    """A stored source no longer parses, so it can be deleted or replaced and not used.

    A ``ValueError`` like the pydantic error it replaces, so callers that skip a bad source still do.
    """

    def __init__(self, source: str, reason: str) -> None:
        self.source = source
        super().__init__(f"stored source {source!r} can't be read: {reason}")


def _log_skipped(exc: SourceUnreadableError) -> None:
    logger.warning("source skipped", source=exc.source, error=str(exc))


def stored_source_doc(
    doc: Mapping[str, Any], labels: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Return a source's doc as gitcrud stores it, with the ``metadata`` block taken from it.

    Args:
        doc: The source, from :meth:`Source.to_yaml_dict`.
        labels: Labels for the block, which the source's next save drops.
    """
    from dfe_engine.gitcrud.metadata import ResourceMetadata, with_metadata

    return with_metadata(
        dict(doc),
        ResourceMetadata(
            description=doc.get("description") or "",
            display_name=doc.get("display_name"),
            labels=dict(labels or {}),
        ),
    )


def _default_standard() -> str:
    from dfe_engine.settings import get_settings

    return get_settings().fieldmap.default_standard


def _parse_stored(name: str, stored: dict[str, Any]) -> Source:
    """The stored document as a source, or :class:`SourceUnreadableError` saying why it isn't one."""
    try:
        source = Source.model_validate(stored)
    except ValidationError as exc:
        reasons = (
            ": ".join(part for part in (".".join(map(str, e["loc"])), e["msg"]) if part)
            for e in exc.errors(include_input=False, include_url=False)[:_UNREADABLE_REASONS]
        )
        raise SourceUnreadableError(name, "; ".join(reasons)) from exc
    except STORED_YAML_ERRORS as exc:
        raise SourceUnreadableError(name, str(exc)) from exc
    if source.source != name:
        # Everything that reads one goes by the name inside, so it would stand for another source.
        raise SourceUnreadableError(name, f"it says it is the source {source.source!r}")
    return source


class SourceValidationError(SourceRegistryError):
    """Source definition failed validation."""


def require_equals_route(source: str, route: Any) -> None:
    """Refuse a fetcher route that compares with anything but ``equals``.

    A fetcher route compares one field to one value, which is all dfe-fetcher's
    routes do, so any other operator is refused rather than compiled as ``equals``.

    Raises:
        SourceValidationError: The route's match operator is not ``equals``.
    """
    if route.match.operator != "equals":
        raise SourceValidationError(
            f"source {source!r}: the fetcher route to {route.source!r} compares "
            f"with {route.match.operator!r}, and a fetcher route matches one field "
            "equalling one value"
        )


def _first_error_message(exc: ValidationError) -> str:
    """The readable half of a pydantic error, so the API can hand it to a caller.

    Keeps the explanation a field validator wrote and drops the report scaffolding
    around it. A caller told only "1 validation error for Source" learns nothing.
    """
    errors = exc.errors()
    if not errors:
        return str(exc)
    first = errors[0]
    location = ".".join(str(part) for part in first.get("loc", ()))
    message = str(first.get("msg", "")).removeprefix("Value error, ")
    return f"{location}: {message}" if location else message


class SourceCoreResourceError(SourceValidationError):
    """A write targets a stored source the engine owns."""

    def __init__(self, *, action: str, source: str) -> None:
        self.source = source
        self.action = action
        super().__init__(
            f"{CORE_RESOURCE_MUTATION_MESSAGE}: cannot {action} source {source!r}, which the "
            "engine owns and reconciles from the deployment's own settings."
        )


class SourceReservedTableError(SourceValidationError):
    """An operator source is named after a table the core manifest owns in the data database."""

    def __init__(self, *, source: str) -> None:
        self.source = source
        super().__init__(
            f"source {source!r} would write to the {source!r} table, which the core schema owns. "
            "Pick another name."
        )


class SourceChangedError(SourceValidationError):
    """The stored source is no longer the one a delete was decided on."""

    def __init__(self, source: str) -> None:
        self.source = source
        super().__init__(f"source {source!r} was changed by another write, so it was not deleted")


class SourceMatchConflictError(SourceValidationError):
    """Two enabled sources share the same receiver condition.

    ``field`` and ``value`` name a single test. A group or a ``when`` condition
    leaves both empty, and the message carries the condition.
    """

    def __init__(
        self,
        *,
        source: str,
        conflicting_source: str,
        condition: str,
        field: str = "",
        value: str = "",
    ) -> None:
        self.source = source
        self.conflicting_source = conflicting_source
        self.field = field
        self.value = value
        super().__init__(
            f"Cannot save source {source!r}: the receiver condition {condition!r} is already "
            f"used by enabled source {conflicting_source!r}. Use a different condition, or "
            f"disable {conflicting_source!r} first."
        )


class SourceAliasConflictError(SourceValidationError):
    """Two enabled sources claim one alias under the same compatibility profile."""

    def __init__(self, *, source: str, conflicting_source: str, profile: str, alias: str) -> None:
        self.source = source
        self.conflicting_source = conflicting_source
        self.profile = profile
        self.alias = alias
        super().__init__(
            f"Cannot save source {source!r}: alias {alias!r} under compatibility profile "
            f"{profile!r} already maps to enabled source {conflicting_source!r}, so a record "
            "carrying it would have two sources."
        )


@dataclass(frozen=True, slots=True)
class RuleProblem:
    """One reason a source's receiver condition is refused.

    Attributes:
        field: The body field at fault: ``when``, ``match`` or ``compat_profiles``.
        detail: What is wrong.
        span: The UTF-16 offsets of the text at fault in ``when``, as a browser indexes it.
    """

    field: str
    detail: str
    span: tuple[int, int] | None = None


class SourceRuleError(SourceValidationError):
    """A source's match, condition or profile bindings would not compile in the receiver."""

    def __init__(self, source: str, problems: list[RuleProblem]) -> None:
        self.source = source
        self.problems = problems
        super().__init__(
            f"source {source!r}: the receiver would refuse its rule. "
            + " ".join(f"{problem.field}: {problem.detail}." for problem in problems)
        )


def _rule_problem(finding: RuleDiagnostic, version: SourceVersion) -> RuleProblem:
    """Where in the source body a scalo.rules finding points, its span as a browser counts it."""
    if version.when is None or not finding.location.endswith(".when"):
        return RuleProblem("match", finding.message)
    span = None
    if finding.span is not None:
        try:
            span = finding.span.utf16_offsets(version.when)
        except ValueError:
            span = None
    return RuleProblem("when", finding.message, span)


def bound_versions(
    bindings: Iterable[CompatBinding], profiles: Mapping[str, CompatProfile]
) -> dict[str, str]:
    """The version each binding to a stored profile compiles: its own, else the profile's current."""
    return {
        binding.profile: profiles[binding.profile].resolve(binding.version)
        for binding in bindings
        if binding.profile in profiles
    }


def binding_problems(
    bindings: Sequence[CompatBinding],
    profiles: Mapping[str, CompatProfile],
    *,
    field: str = "compat_profiles",
) -> list[RuleProblem]:
    """Every binding naming a profile, version or opt-in row that is not stored."""
    problems: list[RuleProblem] = []
    for index, binding in enumerate(bindings):
        where = f"{field}.{index}"
        profile = profiles.get(binding.profile)
        if profile is None:
            problems.append(RuleProblem(where, f"no compatibility profile {binding.profile!r}"))
            continue
        entry = profile.versions.get(profile.resolve(binding.version))
        if entry is None:
            problems.append(
                RuleProblem(where, f"{binding.profile} publishes no version {binding.version}")
            )
            continue
        unknown = sorted(set(binding.opt_in) - set(entry.opt_in))
        if unknown:
            problems.append(
                RuleProblem(
                    where,
                    f"{binding.profile} offers no opt-in row {', '.join(unknown)}, only "
                    f"{', '.join(entry.opt_in) or 'none'}",
                )
            )
    return problems


def rule_id_problems(
    bindings: Iterable[CompatBinding],
    profiles: Mapping[str, CompatProfile],
    source: str,
    *,
    field: str = "compat_profiles",
) -> list[RuleProblem]:
    """Every rule id the bindings would compile for *source* that scalo.rules refuses as too long."""
    from dfe_engine.services.source_routing import COMPAT_RULE_PREFIX, MAX_RULE_ID_LENGTH

    problems: list[RuleProblem] = []
    for binding in bindings:
        profile = profiles.get(binding.profile)
        entry = profile.versions.get(profile.resolve(binding.version)) if profile else None
        for row_id in entry.row_ids() if entry else ():
            rule_id = f"{COMPAT_RULE_PREFIX}{binding.profile}.{row_id}.{source}"
            if len(rule_id) > MAX_RULE_ID_LENGTH:
                problems.append(
                    RuleProblem(
                        field,
                        f"rule id {rule_id!r} is over {MAX_RULE_ID_LENGTH} characters",
                    )
                )
    return problems


def version_problems(
    mine: Mapping[str, str],
    theirs: Iterable[tuple[str, Mapping[str, str]]],
    *,
    field: str = "compat_profiles",
) -> list[RuleProblem]:
    """Every profile *mine* binds at a version one of *theirs* binds differently."""
    held = list(theirs)
    problems: list[RuleProblem] = []
    for profile_id, chosen in sorted(mine.items()):
        clash = next(
            (
                (holder, versions[profile_id])
                for holder, versions in held
                if versions.get(profile_id, chosen) != chosen
            ),
            None,
        )
        if clash is not None:
            problems.append(
                RuleProblem(
                    field,
                    f"{profile_id} {chosen} is bound, and {clash[0]} binds {clash[1]}: one "
                    "version of a profile compiles per deployment",
                )
            )
    return problems


class SourceRegistry:
    """Registry for managing Source definitions.

    Backed by the gitcrud engine (deploy-repo ``config/sources/``) when a
    ``crud`` is provided, else by DirectoryConfigStore (YAML directory as SSoT).
    Provides CRUD operations, validation (unique _source, no match
    conflicts) and change callbacks.
    """

    def __init__(
        self,
        sources_directory: str | Path | None = None,
        writable: bool | None = None,
        refresh_interval: int = 30,
        *,
        crud: GitCrud | None = None,
        posture: WritePosture | None = None,
    ) -> None:
        """Initialize the registry.

        Args:
            sources_directory: Path to the YAML sources directory
                (DirectoryConfigStore backend, ignored when ``crud`` is given).
            writable: Whether writes are allowed. None = auto-detect.
            refresh_interval: Seconds between background cache refresh polls.
            crud: Governed Ops engine over the deploy repo. When provided the
                ``sources`` resource class (config/sources/) is the SSoT and
                every mutation is one git commit.
            posture: Where a gitcrud write lands. A production+team write goes to a
                review branch. None reads the posture from the loaded settings, with
                no forge.
        """
        self._crud = crud
        self._posture = posture
        self._store: DirectoryConfigStore | None = None

        if crud is not None:
            cls = crud.resource_class(_SOURCES_CLASS)
            self._sources_directory = crud.repo_path / cls.directory
            return

        if sources_directory is None:
            raise SourceRegistryError("sources_directory is required without a gitcrud backend")
        self._sources_directory = Path(sources_directory)
        self._sources_directory.mkdir(parents=True, exist_ok=True)

        self._store = DirectoryConfigStore(
            directory=self._sources_directory,
            refresh_interval=refresh_interval,
            writable=writable,
        )
        self._store.start()

    # -----------------------------------------------------------------
    # Backend primitives (gitcrud vs DirectoryConfigStore)
    #
    # ALL backend branching lives here: the CRUD methods above/below call
    # these and never test self._crud themselves.
    # -----------------------------------------------------------------

    def _require_store(self) -> DirectoryConfigStore:
        """Narrow the Optional store once: the directory backend always builds one."""
        if self._store is None:
            raise SourceRegistryError(
                "no DirectoryConfigStore backend (the gitcrud backend is active)"
            )
        return self._store

    def _names(self) -> list[str]:
        """All stored source names."""
        if self._crud is not None:
            return self._crud.list(_SOURCES_CLASS)
        store = self._require_store()
        return sorted({*store.list_tables(), *store._table_files()})

    def stored_names(self) -> list[str]:
        """Every source name main stores, including one whose definition does not parse."""
        return self._names()

    def _get_raw(self, source_name: str) -> dict[str, Any] | None:
        """Raw stored doc for a source, or None when absent.

        Raises:
            SourceUnreadableError: The file is not a YAML mapping.
        """
        if self._crud is not None:
            from dfe_engine.gitcrud.engine import ResourceNotFoundError

            try:
                raw = self._crud.get(_SOURCES_CLASS, source_name)
            except ResourceNotFoundError:
                return None
            except CommitPolicyError, GitopsPathEscapeError:
                raise  # a name gitcrud refuses, not a damaged file
            except STORED_YAML_ERRORS as exc:
                raise SourceUnreadableError(source_name, _NOT_YAML) from exc
        else:
            store = self._require_store()
            # A path names no stored source, and would be read from wherever it points.
            if Path(source_name).name != source_name:
                return None
            raw = store.get(source_name)
            if raw is None and (path := store._table_files().get(source_name)):
                # The store holds no file that doesn't parse, and None would read as deleted.
                try:
                    raw = yaml_load(path) or {}
                except (OSError, *STORED_YAML_ERRORS) as exc:
                    raise SourceUnreadableError(source_name, _NOT_YAML) from exc
        if raw is not None and not isinstance(raw, dict):
            raise SourceUnreadableError(source_name, _NOT_YAML)
        return raw

    def _readable_source(self, name: str) -> Source | None:
        """The stored source *name*, None where none reads."""
        try:
            return self.get_source(name)
        except SourceNotFoundError, SourceUnreadableError:
            return None

    def refuse_home_change(self, home: str) -> None:
        """Refuse naming *home* as your org where a site would lose a source by it.

        Raises:
            SourceBoundError: A source that names no org is written to your org by a site.
            UnreadableResourceError: One may be, by a credential file that doesn't load.
        """
        tenancy = current_tenancy()
        if tenancy is None or tenancy.home == home:
            return
        # Only a fetcher naming no org is written differently by which org is yours, and no
        # site writes one while none is.
        if tenancy.unreadable_credentials and tenancy.home is not None:
            for name, stored in self._stored_sources():
                if "" in stored.fetcher_orgs():
                    refuse_unread_sites(name, tenancy)
        written = {
            source
            for credential in tenancy.credentials
            if credential.relay is not None
            for entry in credential.relay.writes
            for source in entry.sources
        }
        for name in sorted(written):
            stored = self._readable_source(name)
            refuse_added_trouble(name, stored, stored, tenancy, home)

    def refuse_cut_off_deploy(self, source: Source, version_id: str) -> Source:
        """Refuse a deploy of *version_id* that would stop a site writing the source.

        Returns:
            The source as it is once that version is deployed.

        Raises:
            SourceBoundError: A site may write the source and not once this version is deployed.
            UnreadableResourceError: One may, by a credential file that doesn't load.
        """
        deployed = source.model_copy(update={"deployed_version": version_id})
        _refuse_cut_off(source.source, source, deployed)
        return deployed

    def refuse_bound_deploy(self, source: Source, version_id: str) -> None:
        """Refuse a deploy of *version_id* that a site or the save recording it would not take.

        Raises:
            SourceBoundError: As :meth:`refuse_cut_off_deploy`, as is ``UnreadableResourceError``.
            SourceValidationError: :meth:`set_deployed_version` would refuse the version.
        """
        deployed = self.refuse_cut_off_deploy(source, version_id)
        if source.deployed_version != version_id:
            # A core source may be planned, so refusing its deploy is the caller's.
            self._validate_save(deployed, core_reconcile=self.is_core(source.source))

    def _stored_sources(self) -> Iterator[tuple[str, Source]]:
        """Every stored source that reads, by stored name. One that doesn't is logged and left out."""
        for name in self._names():
            try:
                yield name, self.get_source(name)
            except SourceNotFoundError:
                continue
            except SourceUnreadableError as exc:
                _log_skipped(exc)

    @property
    def holds_writes_for_review(self) -> bool:
        """True where an operator's source write lands on a review branch rather than main."""
        if self._crud is None:
            return False
        return (self._posture or WritePosture.from_loaded_settings()).holds_for_review

    def _route_write(
        self,
        crud: GitCrud,
        name: str,
        actor: str,
        message: str,
        write: Callable[[str], Any],
        *,
        engine_owned: bool = False,
    ) -> WriteOutcome:
        """Run a gitcrud write on main or, where production+team refuses main, a review branch.

        An engine-owned write keeps a core source in step and is no operator's edit, so it
        commits to main in every posture.
        """
        if engine_owned:
            done = write("")
            return WriteOutcome(changed=done.changed, commit_sha=done.commit_sha)
        writes = GovernedWrites(crud, posture=self._posture)
        return writes(_SOURCES_CLASS, name, actor, message, write)

    def _put_raw(
        self,
        name: str,
        doc: dict[str, Any],
        *,
        created_by: str | None,
        message: str,
        routing: ReviewRouting | None = None,
        engine_owned: bool = False,
    ) -> str:
        """Write one stored source doc. Returns the destination label for the save log.

        gitcrud: the doc gains the universal gitcrud ``metadata`` block (derived
        from the doc's own description/display_name) and the write is ONE commit
        in the deploy repo. Directory backend: plain YAML write, then a cache refresh.
        """
        if (crud := self._crud) is not None:
            stored = stored_source_doc(doc)
            actor = created_by or "engine"
            outcome = self._route_write(
                crud,
                name,
                actor,
                message,
                lambda branch: crud.put(
                    _SOURCES_CLASS, name, stored, actor=actor, message=message, branch=branch
                ),
                engine_owned=engine_owned,
            )
            if routing is not None:
                routing.record(outcome)
            if outcome.review_required:
                return f"review branch {outcome.branch}"
            return "gitcrud config/sources"

        store = self._require_store()
        yaml_path = self._sources_directory / f"{name}.yaml"
        yaml_path.parent.mkdir(parents=True, exist_ok=True)
        with store._write_lock(yaml_path):
            yaml_dump(doc, yaml_path)
        store.refresh()
        return str(yaml_path)

    def _delete_raw(
        self,
        name: str,
        *,
        created_by: str | None,
        message: str,
        expect: Source | None = None,
        routing: ReviewRouting | None = None,
        engine_owned: bool = False,
    ) -> bool:
        """Remove one stored source doc. False when it did not exist.

        gitcrud: one attributed commit ("(by <created_by>)" suffix, like save).
        Directory backend: unlink, and ``created_by`` is unused.
        """
        if (crud := self._crud) is not None:
            from dfe_engine.gitcrud.engine import ResourceNotFoundError

            commit_msg = f"{message} (by {created_by})" if created_by else message
            actor = created_by or "engine"

            def remove() -> WriteOutcome:
                head = crud.head_revision()
                if expect is not None and self.get_source(name) != expect:
                    raise SourceChangedError(name)
                return self._route_write(
                    crud,
                    name,
                    actor,
                    commit_msg,
                    lambda branch: crud.delete(
                        _SOURCES_CLASS,
                        name,
                        actor=actor,
                        message=commit_msg,
                        base_revision=head,
                        branch=branch,
                    ),
                    engine_owned=engine_owned,
                )

            try:
                outcome = crud.retry_on_conflict(remove)
            except ResourceNotFoundError, SourceNotFoundError:
                return False
            if routing is not None:
                routing.record(outcome)
            return True

        store = self._require_store()
        yaml_path = self._sources_directory / f"{name}.yaml"
        if Path(name).name != name or not yaml_path.exists():
            return False
        with store._write_lock(yaml_path):
            if not yaml_path.exists():
                return False
            if expect is not None:
                store.refresh()
                if self.get_source(name) != expect:
                    raise SourceChangedError(name)
            yaml_path.unlink()
        store.refresh()
        return True

    def _put_many_raw(
        self,
        items: list[tuple[str, str]],
        *,
        created_by: str,
        message: str,
    ) -> None:
        """Bulk-write raw YAML texts (name, text): ONE commit on gitcrud (put_many).

        The directory backend copies the files verbatim (seeding is bootstrap,
        not an operator edit - no per-file commit) and refreshes the cache.
        """
        if not items:
            return
        if self._crud is not None:
            from dfe_engine.yaml_utils import yaml_load_string

            self._crud.put_many(
                [(_SOURCES_CLASS, name, yaml_load_string(text)) for name, text in items],
                actor=created_by,
                message=message,
            )
            return
        store = self._require_store()
        for name, text in items:
            (self._sources_directory / f"{name}.yaml").write_text(text)
        store.refresh()

    # -----------------------------------------------------------------
    # CRUD Operations
    # -----------------------------------------------------------------

    def get_source(self, source_name: str) -> Source:
        """Get a source definition.

        Args:
            source_name: The _source label (e.g. 'filebeat').

        Returns:
            Source model.

        Raises:
            SourceNotFoundError: Source not found.
            SourceUnreadableError: The stored source no longer parses.
        """
        config_data = self._get_raw(source_name)
        if config_data is None:
            raise SourceNotFoundError(f"Source not found: {source_name!r}")

        return _parse_stored(source_name, config_data)

    def core_source_names(self) -> list[str]:
        """Every stored engine-owned source, by name.

        Reads raw docs rather than going through ``list_sources``, which drops any
        source the model cannot parse -- a core one dropped there would be invisible
        to the seeder and still refused by the gates, so unreachable from both sides.
        """
        names = []
        for name in self._names():
            try:
                if self.is_core(name):
                    names.append(name)
            except SourceUnreadableError as exc:
                _log_skipped(exc)
        return sorted(names)

    def is_core(self, source_name: str) -> bool:
        """Whether the STORED source is engine-owned, whatever an incoming body claims.

        Reads the raw doc, so it answers for a stored source the model can no longer
        parse -- which is the one the gates most need to refuse.
        """
        return config_is_core(self._get_raw(source_name))

    def validate_source(self, source: Source) -> None:
        """Run every save-time check without writing, for a caller that writes more than one thing.

        Raises:
            SourceValidationError: The source would be refused by ``save_source``.
        """
        self._validate_save(source)

    def save_source(
        self,
        source: Source | dict[str, Any],
        created_by: str | None = None,
        description: str | None = None,
        *,
        core_reconcile: bool = False,
        routing: ReviewRouting | None = None,
    ) -> Source:
        """Save a source definition to the YAML directory.

        Validates the source (Pydantic + uniqueness + match conflicts)
        before writing.

        Args:
            source: Source model or dict.
            created_by: Username/identity of who made the change.
            description: Description of the change.
            core_reconcile: Engine-only. Permits the write that keeps a core source
                in step with the deployment's settings. No request path sets it.
            routing: Records the write when it went to a review branch instead of main.

        Returns:
            Validated Source model.

        Raises:
            SourceValidationError: Validation failed.
        """
        # Normalize to Source model
        if isinstance(source, dict):
            try:
                source = Source.model_validate(source)
            except Exception as e:
                raise SourceValidationError(f"Invalid source definition: {e}") from e

        # Validate uniqueness and match conflicts
        self._validate_save(source, core_reconcile=core_reconcile)

        # Serialize and write
        config_data = source.to_yaml_dict()

        commit_msg = description or f"source: update {source.source}"
        if created_by:
            commit_msg = f"{commit_msg} (by {created_by})"

        with holding_tenancy():
            # The deploy repo runs its own check, which every writer of it meets.
            if self._crud is None:
                _refuse_cut_off(source.source, self._readable_source(source.source), source)
            dest = self._put_raw(
                source.source,
                config_data,
                created_by=created_by,
                message=commit_msg,
                routing=routing,
                engine_owned=core_reconcile,
            )
        logger.info(f"Saved source {source.source!r} -> {dest}")
        return source

    def create_source_from_write(
        self,
        write: SourceWriteRequest | dict[str, Any],
        *,
        created_by: str | None = None,
        description: str | None = None,
        routing: ReviewRouting | None = None,
    ) -> Source:
        """Create a source from a flat write body (initial version ``1.0.0``)."""
        if isinstance(write, dict):
            try:
                write = SourceWriteRequest.model_validate(write)
            except Exception as e:
                raise SourceValidationError(f"Invalid source definition: {e}") from e

        if not write.source:
            raise SourceValidationError("'source' field is required")

        # Building the Source is where the name rules are enforced, so a bad name
        # has to surface as a validation error the API can map to a 422 rather
        # than as a raw pydantic error nothing catches.
        try:
            source = source_from_write(write, source_name=write.source)
        except ValidationError as e:
            raise SourceValidationError(_first_error_message(e)) from e
        return self.save_source(
            source, created_by=created_by, description=description, routing=routing
        )

    def update_source_from_write(
        self,
        source_name: str,
        write: SourceWriteRequest | dict[str, Any],
        *,
        created_by: str | None = None,
        description: str | None = None,
        deployment_store: Any | None = None,
        routing: ReviewRouting | None = None,
    ) -> Source:
        """Update a source. Version bump only when the deployed version is edited."""
        if isinstance(write, dict):
            try:
                write = SourceWriteRequest.model_validate(write)
            except Exception as e:
                raise SourceValidationError(f"Invalid source definition: {e}") from e

        existing = self.get_source(source_name)
        # Refuse engine-owned sources before merge/origin checks so PUT main
        # stays a 409 conflict, not a 422 about origin None -> receiver.
        if self.is_core(source_name):
            raise SourceCoreResourceError(action="modify", source=source_name)
        try:
            updated = apply_source_write_update(existing, write)
        except ValueError as e:
            raise SourceValidationError(str(e)) from e

        held = routing if routing is not None else ReviewRouting()
        saved = self.save_source(
            updated, created_by=created_by, description=description, routing=held
        )
        invalidate_version = draft_build_version_to_invalidate(existing, updated)
        if invalidate_version is not None and not held.review_required:
            store = self._resolve_deployment_store(deployment_store)
            try:
                if store is not None:
                    store.delete_build(source_name, invalidate_version, source=updated)
            except OSError as exc:  # the source is already saved
                logger.warning("stale build left", source=source_name, error=str(exc))
        return saved

    def set_deployed_version(
        self,
        source_name: str,
        version_id: str,
        *,
        created_by: str | None = None,
        description: str | None = None,
        routing: ReviewRouting | None = None,
    ) -> Source:
        """Record which source version is deployed to ClickHouse runtime."""
        source = self.get_source(source_name)
        if version_id not in source.versions:
            raise SourceValidationError(
                f"Version '{version_id}' is not defined for source '{source_name}'"
            )
        updated = source.model_copy(update={"deployed_version": version_id})
        msg = description or f"source: deploy {source_name} version {version_id}"
        return self.save_source(updated, created_by=created_by, description=msg, routing=routing)

    @staticmethod
    def _resolve_deployment_store(
        store: SourceDeploymentStore | None,
    ) -> SourceDeploymentStore | None:
        """The store to read: the one given, else the one the settings name.

        None when the settings cannot be loaded, which callers treat as no records to
        touch.
        """
        if store is not None:
            return store
        try:
            from dfe_engine.settings import get_settings
            from dfe_engine.source.deployment import SourceDeploymentStore

            return SourceDeploymentStore.from_settings(get_settings())
        except Exception:
            return None

    def delete_source(
        self,
        source_name: str,
        created_by: str | None = None,
        *,
        core_reconcile: bool = False,
        expect: Source | None = None,
        routing: ReviewRouting | None = None,
    ) -> None:
        """Delete a source definition.

        Its build, plan and deploy records stay, for the caller to clear once what the
        source ran is taken down.

        Args:
            source_name: The _source label.
            created_by: Username/identity of who deleted it (gitcrud commit
                attribution, same as save).
            core_reconcile: Engine-only. Permits removing a core source the
                landing table no longer names. No request path sets it.
            expect: The source the delete was decided on, None to delete whatever is there.
            routing: Records the delete when it went to a review branch.

        Raises:
            SourceChangedError: The stored source is no longer *expect*.
            SourceCoreResourceError: The stored source is engine-owned.
        """
        # Its own gate: delete_source does not pass through _validate_save.
        if not (core_reconcile) and self.is_core(source_name):
            raise SourceCoreResourceError(action="delete", source=source_name)

        held = routing if routing is not None else ReviewRouting()
        with holding_tenancy():
            if (
                self._crud is None
                and (self._sources_directory / f"{source_name}.yaml").exists()
                and (tenancy := current_tenancy()) is not None
            ):
                refuse_bound_delete(source_name, tenancy)
            deleted = self._delete_raw(
                source_name,
                created_by=created_by,
                message=f"source: delete {source_name}",
                expect=expect,
                routing=held,
                engine_owned=core_reconcile,
            )
        if not deleted:
            logger.warning(f"Source does not exist: {source_name!r}")
            return
        if held.review_required:
            logger.info(f"Delete of source {source_name!r} is awaiting review")
            return
        logger.info(f"Deleted source {source_name!r}")

    def list_sources(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        """List all source definitions.

        Args:
            enabled_only: If True, only return active sources.

        Returns:
            List of source metadata dicts (source, display_name, state, updated_at).
        """
        results = []
        for table, source in self._stored_sources():
            if enabled_only and not source.enabled:
                continue

            yaml_path = self._sources_directory / f"{table}.yaml"
            try:
                stat = yaml_path.stat()
                updated_at = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
            except OSError:
                updated_at = None

            results.append(
                {
                    "source": source.source,
                    "resource_type": source.resource_type,
                    "display_name": source.display_name,
                    "description": source.description,
                    "state": source.state,
                    "enabled": source.enabled,
                    "current": source.current,
                    "deployed_version": source.deployed_version,
                    "versions": sorted(source.versions.keys()),
                    "header_type": source.header.type if source.header else None,
                    "has_transform": source.transform is not None,
                    "has_fetcher": source.fetcher is not None,
                    "fetcher_orgs": sorted(source.fetcher_orgs()),
                    "external_orgs": sorted(source.external_orgs()),
                    "origin": source.origin,
                    "current_table_topic_type": source.table_topic_type,
                    "views": [v.standard or _default_standard() for v in source.views],
                    "updated_at": updated_at or "",
                }
            )

        return results

    def get_all_sources(
        self,
        enabled_only: bool = False,
        *,
        states: Collection[str] | None = None,
    ) -> list[Source]:
        """Load all source definitions as Source models.

        Args:
            enabled_only: If True, only return ACTIVE sources (compat filter).
            states: Explicit tri-state filter (e.g. {"active", "dormant"} for
                the schema-pre-positioning DDL compile). Wins over enabled_only.

        Returns:
            List of Source models.
        """
        sources = []
        for _, source in self._stored_sources():
            if states is not None:
                if source.state not in states:
                    continue
            elif enabled_only and not source.enabled:
                continue
            sources.append(source)

        return sources

    def source_exists(self, source_name: str) -> bool:
        """Check if a source exists in the registry."""
        try:
            return self._get_raw(source_name) is not None
        except SourceUnreadableError:
            return True

    # -----------------------------------------------------------------
    # Ingest rules: the order and compatibility profiles the sources compile with
    # -----------------------------------------------------------------

    @property
    def ingest_store(self) -> IngestStore | None:
        """Where the ingest rules live: the deploy repo the sources do, or None without one."""
        if self._crud is None:
            return None
        from dfe_engine.ingest.store import IngestStore

        return IngestStore(self._crud, posture=self._posture)

    def ingest_rules(self) -> IngestRules:
        """The rule order, profiles and default bindings, empty without a deploy repo."""
        from dfe_engine.ingest.models import IngestRules

        store = self.ingest_store
        return store.read() if store is not None else IngestRules()

    # -----------------------------------------------------------------
    # Validation
    # -----------------------------------------------------------------

    @staticmethod
    def _refuse_reserved_table(source: Source) -> None:
        """Refuse an operator source whose table is one the core manifest owns, such as ``dlq``, ``detection`` or the landing table.

        The ``main`` core source writes to the landing table through ``core_reconcile``, which skips this gate.
        """
        from dfe_engine.schema.plan import data_table_names
        from dfe_engine.settings import get_settings

        database = get_settings().clickhouse.effective_data_database
        if source.table_name in data_table_names(data_database=database):
            raise SourceReservedTableError(source=source.source)

    def _validate_save(self, source: Source, *, core_reconcile: bool = False) -> None:
        """Validate before saving: not core, unique source, runnable flow, no match conflicts."""
        # Read the STORED doc, not the incoming one: an operator body claiming resource_type is rejected at the model, and a body that omits it must not be able to demote a core source by overwriting it.
        if not (core_reconcile) and self.is_core(source.source):
            raise SourceCoreResourceError(action="modify", source=source.source)
        if not (core_reconcile):
            self._refuse_reserved_table(source)

        candidate_version = source.versions.get(source.current)
        live = source.state != "disabled"

        # A DISABLED source skips every gate below - disabling is exactly how an
        # operator retires a stored source the current rules would reject.
        # active/dormant still reject (a dormant source may activate later).
        ingest = self.ingest_rules() if live else None
        if live and candidate_version is not None and ingest is not None:
            self._validate_receiver_rule(source, candidate_version)
            self._validate_compat(source, candidate_version, ingest)
        if live:
            self._validate_fetcher_routes(source, candidate_version)
            self._validate_fetcher_types(source, candidate_version)
            self._validate_fetcher_schema(source, candidate_version)
            self._validate_engine_arguments(source, candidate_version)
            self._validate_view_standards(source, candidate_version)
            # The version being written is the one a deploy would run, so the flow
            # and the room are judged on it and not on the version already deployed.
            candidate = source.model_copy(update={"deployed_version": source.current})
            self._validate_flow(candidate)
            self._validate_instance_room(candidate)

        others: list[Source] = []
        for table, existing in self._stored_sources():
            if table == source.source:
                continue  # Same source (update)
            # Dormant counts as conflicting, because its schema is pre-positioned and it
            # may activate later. Only a disabled source releases its condition.
            if existing.state != "disabled":
                others.append(existing)

        if live and candidate_version is not None and ingest is not None:
            for existing in others:
                self._refuse_shared_condition(source, candidate_version, existing)
                self._refuse_shared_alias(source, candidate_version, existing)
            self._refuse_second_profile_version(source, candidate_version, others, ingest)

    @staticmethod
    def _refuse_shared_condition(source: Source, version: SourceVersion, existing: Source) -> None:
        """Refuse a condition another enabled source already has, which would never fire.

        Two sources of one catalogue entry conflict on any test they share, because its
        intakes' tests are joined and one source would take the other's records.
        """
        match, held = version.match, existing.match
        same_entry = (
            source.from_catalogue_item is not None
            and source.from_catalogue_item == existing.from_catalogue_item
        )
        if (
            match is not None
            and held is not None
            and (match == held or (same_entry and match.shares_a_test(held)))
        ):
            raise SourceMatchConflictError(
                source=source.source,
                conflicting_source=existing.source,
                condition=match.describe(),
                field=(match.field or "") if match.is_test else "",
                value=match.value if match.is_test else "",
            )
        if version.when is not None and version.when.strip() == (existing.when or "").strip():
            raise SourceMatchConflictError(
                source=source.source, conflicting_source=existing.source, condition=version.when
            )

    @staticmethod
    def _refuse_shared_alias(source: Source, version: SourceVersion, existing: Source) -> None:
        """Refuse an alias another enabled source holds under the same profile."""
        for profile, aliases in sorted(version.aliases.items()):
            held = set(existing.aliases.get(profile, []))
            shared = next((alias for alias in aliases if alias in held), None)
            if shared is not None:
                raise SourceAliasConflictError(
                    source=source.source,
                    conflicting_source=existing.source,
                    profile=profile,
                    alias=shared,
                )

    @staticmethod
    def _validate_receiver_rule(source: Source, version: SourceVersion) -> None:
        """A receiver-routed source's condition must compile in the receiver as written.

        ``always`` is the default flow's rule and compiles to the receiver's
        ``default_source`` rather than to a rule, so it is legal only for the
        reserved source that flow belongs to. Every other match and every ``when``
        is compiled to its receiver rows and checked by scalo.rules under the CEL
        Fast profile the receiver compiles with, so a condition the receiver would
        refuse is refused here, naming where it stopped.

        Raises:
            SourceValidationError: ``always`` outside the main flow.
            SourceRuleError: The rows do not compile.
        """
        # Lazy import: source_routing imports this module (cycle).
        from dfe_engine.services.routing_models import RULE_TARGETS, RuleSet
        from dfe_engine.services.source_routing import (
            MatchTooWideError,
            check_rule_set,
            version_rules,
        )

        match = version.match
        if match is not None and match.is_test and match.operator in RULELESS_OPERATORS:
            if source.source != DEFAULT_LANDING_LABEL:
                raise SourceValidationError(
                    f"source {source.source!r}: match operator {match.operator!r} matches "
                    f"every record, so it is reserved for the {DEFAULT_LANDING_LABEL!r} "
                    "source that defines the main flow"
                )
            return
        label = version.fetcher.landing_label(source.source) if version.fetcher else source.source
        try:
            rules = version_rules(source.source, label, version)
        except MatchTooWideError as exc:
            raise SourceRuleError(source.source, [RuleProblem("match", str(exc))]) from exc
        findings = check_rule_set(RuleSet(targets=list(RULE_TARGETS), rules=rules))
        problems = [_rule_problem(finding, version) for finding in findings if finding.is_error]
        if problems:
            raise SourceRuleError(source.source, problems)

    @staticmethod
    def _validate_compat(source: Source, version: SourceVersion, ingest: IngestRules) -> None:
        """Every profile the source binds, and every alias it names, must exist as written.

        Aliases under a profile the source does not bind are kept, and read once it does.

        Raises:
            SourceRuleError: Naming each binding or alias at fault.
            UnreadableResourceError: A profile it names is stored and doesn't load.
        """
        own = version.compat_profiles
        named = {binding.profile for binding in own or []} | set(version.aliases)
        if unread := sorted(named & ingest.unread):
            raise UnreadableResourceError(f"compatibility profiles don't load: {unread}")
        bindings = list(own) if own is not None else list(ingest.defaults)
        problems = binding_problems(own or [], ingest.profiles)
        problems += rule_id_problems(bindings, ingest.profiles, source.source)
        problems += [
            RuleProblem(f"aliases.{profile_id}", f"no compatibility profile {profile_id!r}")
            for profile_id in sorted(version.aliases)
            if profile_id not in ingest.profiles
        ]
        if problems:
            raise SourceRuleError(source.source, problems)

    @staticmethod
    def _refuse_second_profile_version(
        source: Source, version: SourceVersion, others: list[Source], ingest: IngestRules
    ) -> None:
        """One version of a profile compiles per deployment, so every binding must name it.

        Raises:
            SourceRuleError: A binding names a version another source or the
                deployment's list binds differently.
        """
        from dfe_engine.services.source_routing import effective_bindings

        own = version.compat_profiles
        mine = bound_versions(list(own) if own is not None else ingest.defaults, ingest.profiles)
        theirs = [
            (existing.source, bound_versions(effective_bindings(existing, ingest), ingest.profiles))
            for existing in others
        ]
        theirs.append(("the deployment's list", bound_versions(ingest.defaults, ingest.profiles)))
        problems = version_problems(mine, theirs)
        if problems:
            raise SourceRuleError(source.source, problems)

    @staticmethod
    def _validate_fetcher_routes(source: Source, version: SourceVersion | None) -> None:
        """A fetcher route sends records ELSEWHERE, so it may not name its own source.

        The operator is checked by ``require_equals_route``. That the named source exists is checked when the fetcher instance is compiled:
        a route may legitimately be written before its target is.
        """
        fetcher = version.fetcher if version else None
        for route in fetcher.routes if fetcher else ():
            if route.source == source.source:
                raise SourceValidationError(
                    f"source {source.source!r}: a fetcher route names its own source, and "
                    "records with no route already land there"
                )
            require_equals_route(source.source, route)

    @staticmethod
    def _validate_fetcher_types(source: Source, version: SourceVersion | None) -> None:
        """A source is one connector type, however many connections it polls.

        One schema per source is what keeps its table to one set of columns, so
        the write is refused here. dfe-fetcher takes any mix and is never asked to.
        """
        from dfe_engine.settings import get_settings

        fetcher = version.fetcher if version else None
        if fetcher is None:
            return
        try:
            require_one_type(source.source, {fetcher.source_type: fetcher.config}, get_settings())
        except MixedConnectorTypesError as exc:
            raise SourceValidationError(str(exc)) from exc

    @staticmethod
    def _validate_fetcher_schema(source: Source, version: SourceVersion | None) -> None:
        """A fetcher on its own topic needs a schema, or it saves and can never go live.

        Deploy refuses a version with no schema files, and a version is marked deployed
        without one only when its records land on the shared ``main`` topic. A fetcher
        source on its own topic with none would therefore save, then never deploy, and
        its fetcher instance would never be created.
        """
        # Lazy import: the schema builder imports the source models this module serves.
        from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2

        if version is None or version.fetcher is None or version.fetcher.topic != "own":
            return
        if SchemaBuilderV2.version_snapshot_has_schema_files(version):
            return
        # The console shows this message as it stands, so it names the console's own fields.
        raise SourceValidationError(
            f"source {source.source!r}: a fetcher on its own topic needs a schema or it can "
            "never be deployed. Set its Topic to 'Shared table', or give it a Meta Schema"
        )

    @staticmethod
    def _validate_engine_arguments(source: Source, version: SourceVersion | None) -> None:
        """A set engine must follow its variant's argument rule. A blank one follows the default."""
        engine = version.effective_schema().engine if version else ""
        if not (engine):
            return
        try:
            engine_registry().validate_arguments(engine)
        except InvalidEngineError as exc:
            raise SourceValidationError(f"source {source.source!r}: {exc}") from exc

    @staticmethod
    def _validate_view_standards(source: Source, version: SourceVersion | None) -> None:
        """Each view's standard has a map, and no two views resolve to the same one."""
        from dfe_engine.fieldmap.registry import known_standards
        from dfe_engine.settings import get_settings

        if version is None or not version.views:
            return
        settings = get_settings().fieldmap
        known = known_standards(settings.fieldmaps_dir)
        for_rules = known_standards(settings.fieldmaps_dir, with_default=True)
        seen: set[str] = set()
        for view in version.views:
            standard = view.standard or settings.default_standard
            if standard not in known:
                raise SourceValidationError(
                    f"source {source.source!r}: no field map for view standard {standard!r}. "
                    f"Known: {', '.join(sorted(known))}"
                )
            if standard in seen:
                raise SourceValidationError(
                    f"source {source.source!r}: two views resolve to standard {standard!r}"
                )
            seen.add(standard)
            if view.rule_standard and view.rule_standard not in for_rules:
                raise SourceValidationError(
                    f"source {source.source!r}: no default field map for rule standard "
                    f"{view.rule_standard!r}. Known: {', '.join(sorted(for_rules))}"
                )

    def _validate_flow(self, source: Source) -> None:
        """The source's stages must be runnable on this deployment.

        The resolver holds every transport rule (what the deployment offers, what
        each app carries, what archiving needs), so the save path asks it rather
        than restating any of them. An archive on a profile that deploys no archiver
        is refused here and not in the resolver, which also compiles the sources
        already stored.
        """
        from dfe_engine.appmgmt import instances
        from dfe_engine.settings import get_settings
        from dfe_engine.source.flow import (
            FlowError,
            archiver_offer_gap,
            resolve_flow,
        )

        settings = get_settings()
        try:
            flow = resolve_flow(source, settings)
        except FlowError as exc:
            raise SourceValidationError(str(exc)) from exc
        deployed = (
            {i.service for i in instances.list_instances(self._crud)}
            if self._crud is not None
            else set()
        )
        gap = archiver_offer_gap(flow, settings, deployed=deployed)
        if gap is not None:
            raise SourceValidationError(gap)

    def _validate_instance_room(self, source: Source) -> None:
        """A stage needing its OWN deployment must have one free here.

        Kubernetes renders an Argo Application per overlay, so there is always
        room. Compose declares its services in a committed file and creates none
        at run time, so the first source to need a one-per-source app takes the
        resident container and the next is refused rather than stored and never
        run.
        """
        if self._crud is None:
            return
        from dfe_engine.appmgmt import instances
        from dfe_engine.settings import get_settings
        from dfe_engine.source.flow import (
            FETCHER_SERVICE,
            FlowError,
            resolve_flow,
            stage_instance_ceiling,
        )

        settings = get_settings()
        try:
            flow = resolve_flow(source, settings)
        except FlowError:  # _validate_flow already reported it
            return

        # An external transform is the customer's pipeline, so it takes no deployment of ours.
        needed = {flow.transform.app} if flow.transform and flow.transform.app else set()
        if source.fetcher is not None:
            needed.add(FETCHER_SERVICE)
        for service in sorted(needed):
            app = instances.instance_of(service, source.source)
            ceiling = stage_instance_ceiling(app.descriptor, settings)
            allowed, reason = instances.additional_instance_allowed(self._crud, app, ceiling)
            if not allowed:
                raise SourceValidationError(f"source {source.source!r}: {reason}")
        if source.fetcher is not None and source.state == "active":
            self._validate_shared_room(source, settings)

    def _validate_shared_room(self, source: Source, settings: Any) -> None:
        """A fetched source sharing one container with the others must not clash with them.

        Judged on the overlay a deploy would write, org included, against the
        instances already there, so a source the render would leave out is refused
        at save rather than stored and never run.
        """
        from dfe_engine.appmgmt import appconfig, instances, routing
        from dfe_engine.gitcrud.engine import ResourceNotFoundError
        from dfe_engine.source.flow import FETCHER_SERVICE

        if self._crud is None:
            return
        app = instances.instance_of(FETCHER_SERVICE, source.source)
        # Only a deployment whose one fetcher reads the engine's render shares it.
        if not (
            appconfig.shares_one_container(app.descriptor, settings) and appconfig.enabled(settings)
        ):
            return
        tenancy = current_tenancy()
        org = source.fetcher.org if source.fetcher is not None else None
        judged = source
        if tenancy is None and org and source.fetcher is not None:
            # With no orgs to read, the org is judged by its own name.
            vid = source.runtime_version_id()
            runtime = source.version(vid)
            bare = runtime.model_copy(
                update={"fetcher": source.fetcher.model_copy(update={"org": None})}
            )
            judged = source.model_copy(update={"versions": {**source.versions, vid: bare}})
        try:
            compiled = routing.compile_for(
                app.descriptor,
                _WithCandidate(self, judged),
                settings,
                instance=source.source,
                tenancy=tenancy,
            )
        except routing.RoutingNotApplicableError:
            return  # an org nobody registered, which the save refuses on its own
        if judged is not source:
            compiled["org_id"] = org
        try:
            doc = instances.read_overlay(self._crud, app)
        except ResourceNotFoundError:
            doc = instances.initial_overlay(app)
        routing.apply(app.descriptor, doc, compiled)
        refusal = appconfig.shared_refusal(self._crud, app.descriptor, source.source, doc, settings)
        if refusal:
            raise SourceValidationError(refusal)

    # -----------------------------------------------------------------
    # Built-in Sources
    # -----------------------------------------------------------------

    def seed_builtin_sources(self, overwrite: bool = False) -> int:
        """Seed the sources directory with the built-in source definitions.

        Copy-on-adopt: the definitions are data in dfe-schemas' ``sources/`` and
        are copied into the deployment's sources store. Non-destructive by
        default -- skips sources that already exist. On the gitcrud backend all
        seeds land in ONE commit.

        Args:
            overwrite: If True, overwrite existing source definitions.

        Returns:
            Number of sources seeded.
        """
        from dfe_engine.schema.plan import core_schemas_root
        from dfe_engine.source.core_sources import shipped_source_files

        shipped = shipped_source_files(core_schemas_root())
        if not shipped:
            logger.warning(f"dfe-schemas ships no source definitions under {core_schemas_root()}")

        items: list[tuple[str, str]] = []
        for source_name, resource in shipped.items():
            if not overwrite and self.source_exists(source_name):
                logger.debug(f"Built-in source {source_name!r} already exists, skipping")
                continue

            try:
                items.append((source_name, self._named(resource, source_name)))
                logger.info(f"Seeded built-in source: {source_name}")
            except Exception as e:
                logger.warning(f"Failed to seed source {source_name!r}: {e}")

        self._put_many_raw(
            items,
            created_by="engine",
            message="source: seed built-in sources",
        )
        return len(items)

    @staticmethod
    def _named(resource: Path, source_name: str) -> str:
        """The shipped definition with its ``source`` name filled from the filename.

        dfe-schemas names a source by its file so one definition can be adopted
        under whatever name a deployment gives it. The stored copy carries the
        name, because every read path validates a Source model.
        """
        from dfe_engine.yaml_utils import yaml_dump_string, yaml_load_string

        doc = yaml_load_string(resource.read_text(encoding="utf-8")) or {}
        doc.setdefault("source", source_name)
        return yaml_dump_string(doc)

    # -----------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------

    def close(self) -> None:
        """Stop background refresh and cleanup."""
        if self._store is not None:
            self._store.stop()


_tenancy_reader: Callable[[], Any] | None = None
"""Reads the orgs a fetched source's org compiles against, set once the engine holds them."""


_tenancy_hold: AbstractContextManager[Any] | None = None
"""The lock every credential write takes, so none lands between a check and its write."""


def read_tenancy_from(
    reader: Callable[[], Any] | None, hold: AbstractContextManager[Any] | None = None
) -> None:
    """Set where a source save reads the orgs from, or stop reading them with None.

    *hold* is the credential writes' lock, which a source write is checked and made under.
    """
    global _tenancy_reader, _tenancy_hold
    _tenancy_reader = reader
    _tenancy_hold = hold


def holding_tenancy() -> AbstractContextManager[Any]:
    """The credential writes' lock, or nothing where no engine gave one."""
    return _tenancy_hold if _tenancy_hold is not None else nullcontext()


def _refuse_cut_off(name: str, before: Source | None, after: Source | None) -> None:
    """Refuse a change that stops a site writing the source *name*.

    Raises:
        SourceBoundError: A site may write *before* and may not write *after*.
        UnreadableResourceError: One may, by a credential file that doesn't load.
    """
    # One that did not read was in no site's reach, and the orgs are read only for a change.
    if before is None or (after is not None and reads_alike(before, after)):
        return
    if (tenancy := current_tenancy()) is not None:
        refuse_added_trouble(name, before, after, tenancy, tenancy.home)


def check_bound_source(crud: GitCrud, name: str, doc: dict[str, Any] | None) -> None:
    """The deploy repo's check on a source being written, or deleted where *doc* is None.

    Raises:
        SourceBoundError: A site writes the source and would not be able to after this.
        UnreadableResourceError: One may write it, by a credential file that doesn't load.
    """
    try:
        stored = SourceRegistry(crud=crud)._get_raw(name)
    except SourceUnreadableError:
        stored = None
    if doc is None:
        if (tenancy := current_tenancy()) is not None:
            refuse_bound_delete(name, tenancy)
        return
    read: list[Source | None] = []
    for raw in (stored, doc):
        try:
            read.append(None if raw is None else _parse_stored(name, raw))
        except SourceUnreadableError:
            read.append(None)
    _refuse_cut_off(name, read[0], read[1])


def current_tenancy() -> Any | None:
    """Return the orgs as they are now, or None where nothing reads them."""
    return _tenancy_reader() if _tenancy_reader is not None else None


class _WithCandidate:
    """A source reader that answers for one source being saved as it will be stored."""

    def __init__(self, registry: Any, candidate: Source) -> None:
        self._registry = registry
        self._candidate = candidate

    def ingest_rules(self) -> Any:
        """Return the stored ingest rules."""
        return self._registry.ingest_rules()

    def get_source(self, source_name: str, /) -> Source:
        """Return the candidate under its own name, any other as stored."""
        if source_name == self._candidate.source:
            return self._candidate
        return self._registry.get_source(source_name)

    def get_all_sources(
        self, enabled_only: bool = False, *, states: Collection[str] | None = None
    ) -> list[Source]:
        """Return the stored sources."""
        return self._registry.get_all_sources(enabled_only, states=states)
