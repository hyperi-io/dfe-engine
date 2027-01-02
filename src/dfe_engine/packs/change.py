#  Project:      dfe-engine
#  File:         packs/change.py
#  Purpose:      Work out what installing, updating or removing a pack changes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A pack change as a diff of the deploy repo, worked out and checked before any write.

Each kind of content is a :class:`ContentKind`. The planner knows no kind by name, so
what an object means to the engine stays with the code that already owns it.
"""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Protocol

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version
from ruamel.yaml import YAMLError

from dfe_engine.feeds.store import CHOICES, FEEDS
from dfe_engine.gitcrud.staged import StagedCrud
from dfe_engine.ingest.models import RuleOrder
from dfe_engine.ingest.store import ORDER_SETTING, SETTINGS_CLASS
from dfe_engine.packs.console import CONSOLE_KINDS, console_object, console_problem, sources_read
from dfe_engine.packs.feed_files import feed_files
from dfe_engine.packs.manifest import AppNeed, Pack, PackError, PackItem
from dfe_engine.packs.orgs import KINDS_NAMING_ORGS
from dfe_engine.packs.record import (
    RECORD_CLASS,
    ConsoleObject,
    InstallRecord,
    OwnedObject,
    Ref,
    StoredObject,
    canonical,
    content_hash,
    differing_paths,
    read_object,
    read_records,
)
from dfe_engine.packs.routing import overlaps, reordered
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

_SOURCES = "sources"


def _key(ref: Ref) -> Ref:
    """Return *ref* in the one form names are compared in."""
    return ref[0], ref[1].casefold()


def _named(refs: Iterable[Ref]) -> str:
    return ", ".join(f"{kind}/{name}" for kind, name in sorted(refs))


class PackChangeError(Exception):
    """A change refused as a whole, with nothing written.

    Attributes:
        code: What a client branches on.
        objects: The objects that stand in the way, as ``kind/id``.
    """

    def __init__(self, code: str, message: str, objects: Iterable[Ref] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.objects = [f"{kind}/{name}" for kind, name in sorted(objects)]


class ContentRefusedError(ValueError):
    """An object the engine's own save would refuse.

    Attributes:
        code: The code that save answers with.
    """

    def __init__(self, item: PackItem | Ref, detail: str, code: str = "validation_error") -> None:
        kind, name = item if isinstance(item, tuple) else (item.kind, item.name)
        super().__init__(f"{kind}/{name}: {detail}")
        self.code = code


@dataclass(frozen=True, slots=True)
class Target:
    """What an object is compiled for."""

    pack: str
    version: str
    orgs: tuple[str, ...]
    released: bool = False
    """The pack lets go of the object, so an org is only ever taken off it."""


class ContentKind(Protocol):
    """How one kind of pack content becomes an object in the deploy repo."""

    @property
    def name(self) -> str:
        """The pack directory, which is also the gitcrud class."""
        ...

    @property
    def engine_paths(self) -> tuple[str, ...]:
        """The dot-paths of a stored doc that the engine writes by itself."""
        ...

    def compile(
        self, item: PackItem, stored: dict[str, Any] | None, target: Target
    ) -> dict[str, Any]:
        """Return the doc to store, as an edit of *stored* where there is one.

        Raises:
            ContentRefusedError: The content is not a valid object of this kind.
        """
        ...

    def check(self, item: PackItem, doc: dict[str, Any]) -> None:
        """Run the checks a save of *doc* runs, once every object of the kind is staged.

        Raises:
            ContentRefusedError: A save would refuse it.
        """
        ...

    def reads(self, name: str, doc: Mapping[str, Any]) -> set[Ref]:
        """Return the objects the stored *doc* of *name* stops working without."""
        ...

    def follow(
        self, name: str, stored: dict[str, Any], was: Sequence[str], target: Target
    ) -> dict[str, Any]:
        """Return a doc the pack doesn't write, moved from the orgs it *was* for to the target's.

        The orgs are the install's to set, so they move and every other edit stays.

        Raises:
            PackChangeError: It is still for an org the install drops, and can't be moved.
            ContentRefusedError: It isn't a valid object, so whose it is can't be told.
        """
        ...


class NeededApps(Protocol):
    """How the apps a pack needs are looked up and deployed."""

    @property
    def name(self) -> str:
        """The gitcrud class an app's values overlay is in."""
        ...

    def engine_paths(self, overlay: str) -> tuple[str, ...]:
        """Return the dot-paths of *overlay* that the engine writes by itself."""
        ...

    def overlays(self, needs: Sequence[AppNeed]) -> dict[str, dict[str, Any]]:
        """Return the overlay each stack-wide app runs from, by its name.

        Raises:
            PackChangeError: This DFE can't run one of the apps.
        """
        ...

    @property
    def pins_known(self) -> bool:
        """Whether this deployment says which app charts it can deploy."""
        ...

    def service(self, overlay: str) -> str:
        """Return the app *overlay* deploys."""
        ...

    def running(self, overlay: str) -> bool:
        """Whether the app of *overlay* is deployed, under any name."""
        ...

    def sources_for(self, service: str) -> set[str]:
        """Return each source left that is to run *service*, on or off, deployed or not."""
        ...

    def not_running(self, need: AppNeed) -> str | None:
        """Return why the app of a source that needs it doesn't run yet, None where it does.

        Raises:
            PackChangeError: This DFE can't run the source.
        """
        ...

    def own_files(self, source: str) -> list[str]:
        """Return the name of each overlay and parked file kept for *source* alone."""
        ...

    def authored(self, name: str) -> bool:
        """Whether an operator changed the overlay or parked file *name*."""
        ...


class Action(StrEnum):
    """What a change does to one object."""

    CREATE = "create"
    UPDATE = "update"
    UNCHANGED = "unchanged"
    DELETE = "delete"
    KEEP = "keep"
    """An operator edited it, so the edits stay and the pack still owns it."""
    RELEASE = "release"
    """The pack no longer has it, and it stays: it was edited, or something else has it."""
    MISSING = "missing"
    """The pack owns it and it is gone, so it stays gone."""


@dataclass(frozen=True, slots=True)
class ObjectChange:
    """What a change does to one object.

    Attributes:
        differs: For a kept object, each dot-path where it is not what the pack holds.
    """

    kind: str
    name: str
    action: Action
    differs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PackChange:
    """A whole change, checked and ready to commit.

    Attributes:
        record: The install record afterwards, None once the pack is removed.
        writes: Each doc to write, as gitcrud's ``put_many`` takes them.
        deletions: Each resource to delete, the same way.
        base_revision: The head it was worked out from.
    """

    pack: str
    from_version: str | None
    record: InstallRecord | None
    base_revision: str | None
    objects: tuple[ObjectChange, ...] = ()
    writes: tuple[tuple[str, str, dict[str, Any]], ...] = ()
    deletions: tuple[Ref, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        """Whether there is nothing to write."""
        return not self.writes and not self.deletions

    def touched(self, kind: str, *actions: Action) -> list[str]:
        """Return the ids of one kind the change does any of *actions* to."""
        return [o.name for o in self.objects if o.kind == kind and o.action in actions]


@dataclass(slots=True)
class _Draft:
    """A change while it is worked out."""

    objects: list[ObjectChange] = field(default_factory=list)
    owned: list[OwnedObject] = field(default_factory=list)
    console: list[ConsoleObject] = field(default_factory=list)
    writes: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    deletions: list[Ref] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    missing: set[Ref] = field(default_factory=set)
    # What each pack this one doesn't need owns, by the object.
    strangers: dict[Ref, str] = field(default_factory=dict)
    # Sources gone from main that the console items left out read.
    lost: set[str] = field(default_factory=set)


class Planner:
    """Works a change out against one staged view of the deploy repo.

    A planner plans one change: it stages what it plans.

    Args:
        view: The deploy repo as it stands, which the planner stages the change over.
        kinds: The content this engine can install, each after the kinds it reads.
        apps: The apps this DFE can run.
        stack: The version of DFE that is running, None when it isn't known.
        database: The database the sources' tables are in.
        console_sources: Returns each source the console can show once the change is staged.
        has_console: Whether this DFE has a console.
    """

    def __init__(
        self,
        view: StagedCrud,
        kinds: Sequence[ContentKind],
        apps: NeededApps,
        *,
        stack: str | None,
        database: str,
        console_sources: Callable[[], Collection[str]],
        has_console: bool,
    ) -> None:
        self._view = view
        self._apps = apps
        self._console_sources = console_sources
        self._has_console = has_console
        self._kinds = {kind.name: kind for kind in kinds}
        self._stack = stack
        self._database = database
        self._records = read_records(view)

    def orgs_of(self, name: str) -> tuple[str, ...]:
        """Return the orgs the pack *name* is installed for, none where it isn't installed."""
        record = self._records.get(name)
        return record.orgs if record is not None else ()

    def install(self, pack: Pack, orgs: Sequence[str], given: Mapping[str, Any]) -> PackChange:
        """Plan the first install of *pack*. A repeat of the same install plans nothing.

        Raises:
            PackChangeError: The pack is installed another way, or can't be installed here.
            PackError: The parameters don't fit the pack.
            ContentRefusedError: An object the engine's own save would refuse.
        """
        manifest = pack.manifest
        named = tuple(sorted(set(orgs)))
        set_values = pack.given(given)
        installed = self._records.get(manifest.name)
        if installed is None:
            return self._apply(pack, None, named, set_values)
        same = installed.version == manifest.version and installed.orgs == named
        if same and canonical(pack.values(installed.parameters)) == canonical(
            pack.values(set_values)
        ):
            return self._unchanged(installed)
        raise PackChangeError(
            "pack_installed",
            f"pack {manifest.name!r} is installed at {installed.version} with other settings: "
            "update it instead",
        )

    def update(
        self, pack: Pack, orgs: Sequence[str] | None, given: Mapping[str, Any]
    ) -> PackChange:
        """Plan the move of an installed pack to the version shipped, or to new settings.

        Orgs left out, and each parameter left out, stay as installed. A parameter given
        as null goes back to its default.

        Raises:
            PackChangeError: The pack isn't installed, or something reads what it drops.
            PackError: The parameters don't fit the pack.
            ContentRefusedError: An object the engine's own save would refuse.
        """
        installed = self._installed(pack.manifest.name)
        declared = pack.manifest.parameters
        kept = {name: v for name, v in installed.parameters.items() if name in declared}
        named = installed.orgs if orgs is None else tuple(sorted(set(orgs)))
        if not named:
            raise PackError(installed.name, ["its orgs were deleted, so name the orgs it is for"])
        change = self._apply(pack, installed, named, pack.given({**kept, **given}))
        dropped = sorted(set(installed.parameters) - set(kept))
        if not dropped:
            return change
        note = f"the pack no longer has the parameters {', '.join(dropped)}"
        return replace(change, warnings=(*change.warnings, note))

    def remove(self, name: str) -> PackChange:
        """Plan the removal of an installed pack, keeping each object an operator edited.

        Raises:
            PackChangeError: The pack isn't installed, or something still needs it.
        """
        installed = self._installed(name)
        users = sorted(r.name for r in self._records.values() if name in r.needs and r.name != name)
        if users:
            raise PackChangeError(
                "pack_in_use",
                f"pack {name!r} is needed by the installed packs {', '.join(users)}",
                [(RECORD_CLASS, user) for user in users],
            )
        draft = _Draft()
        self._drop_all(name, installed.hashes, draft)
        self._drop_apps(name, installed.hashes, draft)
        self._refuse_orphans(name, draft.deletions)
        self._settle_order(draft)
        return PackChange(
            pack=name,
            from_version=installed.version,
            record=None,
            base_revision=self._view.base_revision,
            objects=tuple(draft.objects),
            writes=tuple(draft.writes),
            deletions=((RECORD_CLASS, name), *draft.deletions),
            warnings=tuple(draft.warnings),
        )

    def _installed(self, name: str) -> InstallRecord:
        record = self._records.get(name)
        if record is None:
            raise PackChangeError("pack_not_installed", f"pack {name!r} is not installed")
        return record

    def _unchanged(self, record: InstallRecord) -> PackChange:
        """Say what became of each object, writing none of them again."""

        def found(owned: OwnedObject) -> Action:
            if owned.kind in CONSOLE_KINDS:
                return Action.UNCHANGED
            stored = self._look((owned.kind, owned.id))
            if stored is None:
                return Action.MISSING
            return Action.UNCHANGED if stored.hash == owned.hash else Action.KEEP

        return PackChange(
            pack=record.name,
            from_version=record.version,
            record=record,
            base_revision=self._view.base_revision,
            objects=tuple(ObjectChange(o.kind, o.id, found(o)) for o in record.objects),
        )

    def _apply(
        self,
        pack: Pack,
        installed: InstallRecord | None,
        orgs: tuple[str, ...],
        given: dict[str, Any],
    ) -> PackChange:
        manifest = pack.manifest
        draft = _Draft()
        self._check_needs(pack, draft)
        needed = manifest.needs.apps
        overlays = self._apps.overlays(needed)
        if needed and not self._apps.pins_known:
            draft.warnings.append(
                "This DFE doesn't say which charts it pins, so whether it can deploy the apps "
                "the pack needs wasn't checked"
            )
        items = pack.filled(given, orgs=orgs, database=self._database)
        mine = installed.hashes if installed is not None else {}
        was = installed.orgs if installed is not None else ()
        shipped = {(item.kind, item.name) for item in items}
        shipped |= {(self._apps.name, name) for name in overlays}
        gone = {ref: written for ref, written in mine.items() if ref not in shipped}
        relied_on = {manifest.name, *manifest.needs.packs}
        ours = {_key(ref) for ref in shipped}
        for record in self._records.values():
            if record.name in relied_on:
                ours |= {_key(ref) for ref in record.hashes}
        for record in self._records.values():
            theirs = {_key(ref) for ref in record.hashes} - ours
            draft.strangers |= dict.fromkeys(theirs, record.name)
        met = [
            (other.name, need)
            for other in self._records.values()
            if other.name != manifest.name
            for need in other.apps
            if need.source is not None and need.source in self._apps.sources_for(need.app)
        ]
        target = Target(manifest.name, manifest.version, orgs)
        self._drop_all(manifest.name, gone, draft, was, target)
        # After the drops, so an object can be renamed to another case of its name.
        self._refuse_taken(manifest.name, items, mine)
        # Ahead of the sources, so a pack can bring the app its own source needs.
        self._settle_apps(overlays, mine, draft)
        for kind in self._kinds.values():
            staged = [
                (item, doc)
                for item in items
                if item.kind == kind.name
                and (doc := self._settle(kind, item, mine, was, target, draft)) is not None
            ]
            written = {(cls, name) for cls, name, _ in draft.writes}
            for item, doc in staged:
                self._refuse_strangers(item, kind.reads(item.name, doc), draft)
                if (item.kind, item.name) in written:
                    kind.check(item, doc)
        self._check_app_sources(needed, draft)
        self._refuse_app_losses(manifest.name, met)
        self._settle_console(items, installed, draft)
        self._drop_apps(manifest.name, gone, draft)
        self._refuse_orphans(manifest.name, draft.deletions)
        self._settle_order(draft)
        own = {name for kind, name in shipped if kind == "sources"}
        draft.warnings += overlaps(self._view, manifest.covers, own)
        record = InstallRecord(
            name=manifest.name,
            version=manifest.version,
            orgs=orgs,
            parameters=given,
            needs=manifest.needs.packs,
            apps=needed,
            objects=tuple(sorted(draft.owned, key=lambda o: (o.kind, o.id))),
            console=tuple(draft.console),
            lost_sources=tuple(sorted(draft.lost)),
        )
        # First, so a conflict names the pack rather than one of its objects.
        doc = record.to_doc()
        same = installed is not None and canonical(installed.to_doc()) == canonical(doc)
        writes = [] if same else [(RECORD_CLASS, record.name, doc)]
        return PackChange(
            pack=manifest.name,
            from_version=installed.version if installed is not None else None,
            record=record,
            base_revision=self._view.base_revision,
            objects=tuple(draft.objects),
            writes=(*writes, *draft.writes),
            deletions=tuple(draft.deletions),
            warnings=tuple(draft.warnings),
        )

    def _settle(
        self,
        kind: ContentKind,
        item: PackItem,
        mine: Mapping[Ref, str],
        was: Sequence[str],
        target: Target,
        draft: _Draft,
    ) -> dict[str, Any] | None:
        """Plan one object of the pack, returning its doc where the repo is to hold the pack's."""
        ref = (kind.name, item.name)
        stored, written = self._look(ref), mine.get(ref)
        if written is None:
            return self._write(kind, item, None, kind.compile(item, None, target), written, draft)
        if stored is None:
            draft.missing.add(ref)
            draft.owned.append(OwnedObject(kind=kind.name, id=item.name, hash=written))
            draft.objects.append(ObjectChange(*ref, Action.MISSING))
            return None
        if stored.doc is None:
            self._refuse_stuck_org(ref, was, target)
            draft.warnings.append(f"{kind.name}/{item.name} can't be read, so it stays as it is")
            return self._keep(ref, written, (), draft)
        if stored.hash == written:
            shipped = self._shipped(kind, item, stored.doc, target, draft.missing)
            if shipped is not None:
                return self._write(kind, item, stored.doc, shipped, written, draft)
            draft.warnings.append(
                f"{kind.name}/{item.name} stays as it is: it reads what an operator deleted"
            )
        else:
            shipped = self._if_valid(kind, item, stored.doc, target)
        moved = kind.follow(item.name, stored.doc, was, target)
        if shipped is not None and (
            content_hash(moved, kind.engine_paths) == content_hash(shipped, kind.engine_paths)
        ):
            # The pack now ships the edit itself, so the object follows it again.
            return self._write(kind, item, stored.doc, shipped, written, draft)
        if canonical(moved) != canonical(stored.doc):
            draft.writes.append((*ref, self._stage(ref, moved)))
            if stored.hash == written:
                written = content_hash(moved, kind.engine_paths)
        differs = differing_paths(moved, shipped, kind.engine_paths) if shipped is not None else ()
        return self._keep(ref, written, differs, draft)

    @staticmethod
    def _keep(ref: Ref, written: str, differs: tuple[str, ...], draft: _Draft) -> None:
        """Leave the operator's copy of an object the pack still owns."""
        draft.owned.append(OwnedObject(kind=ref[0], id=ref[1], hash=written))
        draft.objects.append(ObjectChange(*ref, Action.KEEP, differs))

    def _write(
        self,
        kind: ContentKind,
        item: PackItem,
        stored: dict[str, Any] | None,
        shipped: dict[str, Any],
        written: str | None,
        draft: _Draft,
    ) -> dict[str, Any]:
        """Plan the pack's own copy of an object, and return it."""
        ref = (kind.name, item.name)
        doc = self._stage(ref, shipped)
        now = content_hash(doc, kind.engine_paths)
        action = Action.CREATE if stored is None else Action.UPDATE
        draft.objects.append(ObjectChange(*ref, Action.UNCHANGED if now == written else action))
        draft.owned.append(OwnedObject(kind=kind.name, id=item.name, hash=now))
        if canonical(doc) != canonical(stored):
            draft.writes.append((*ref, doc))
        return doc

    def _stage(self, ref: Ref, doc: dict[str, Any]) -> dict[str, Any]:
        """Lay one object over the view, returning it as it reads back.

        Raises:
            ContentRefusedError: YAML can't hold it.
        """
        try:
            return self._view.stage(*ref, doc)
        except YAMLError as exc:
            raise ContentRefusedError(ref, str(exc)) from exc

    @staticmethod
    def _shipped(
        kind: ContentKind,
        item: PackItem,
        stored: dict[str, Any],
        target: Target,
        missing: Collection[Ref],
    ) -> dict[str, Any] | None:
        """Return the pack's copy of an unedited object, None where it reads one of *missing*.

        Raises:
            ContentRefusedError: The save's own checks refuse it for another reason.
        """
        try:
            doc = kind.compile(item, stored, target)
        except ContentRefusedError:
            if kind.reads(item.name, stored) & set(missing):
                return None
            raise
        return None if kind.reads(item.name, doc) & set(missing) else doc

    @staticmethod
    def _if_valid(
        kind: ContentKind, item: PackItem, stored: dict[str, Any], target: Target
    ) -> dict[str, Any] | None:
        """Return the pack's copy of an edited object, None where nothing valid can be made of it."""
        # The edit may be one the pack's own form can't follow, such as another origin.
        for base in (stored, None):
            try:
                return kind.compile(item, base, target)
            except ContentRefusedError:
                continue
        return None

    def _settle_apps(
        self, overlays: Mapping[str, dict[str, Any]], mine: Mapping[Ref, str], draft: _Draft
    ) -> None:
        """Plan the overlay of each app needed, where nothing runs the app yet.

        An overlay another pack wrote is owned by both, so it goes with the last of them.
        """
        for name, wanted in overlays.items():
            ref = (self._apps.name, name)
            stored = self._look(ref)
            shared = next((r.hashes[ref] for r in self._records.values() if ref in r.hashes), None)
            written = mine.get(ref) or (shared if stored is not None else None)
            if written is None and self._apps.running(name):
                continue
            if written is None:
                doc = self._view.stage(*ref, wanted)
                draft.writes.append((*ref, doc))
                written = content_hash(doc, self._apps.engine_paths(name))
                change = ObjectChange(*ref, Action.CREATE)
            elif stored is None:
                change = ObjectChange(*ref, Action.MISSING)
            else:
                paths = self._apps.engine_paths(name)
                differs = differing_paths(stored.doc or {}, wanted, paths)
                change = ObjectChange(*ref, Action.KEEP if differs else Action.UNCHANGED, differs)
            draft.owned.append(OwnedObject(kind=ref[0], id=name, hash=written))
            draft.objects.append(change)

    def _check_app_sources(self, needed: Sequence[AppNeed], draft: _Draft) -> None:
        """Check each app needed for a source, once every source is staged."""
        for need in needed:
            if need.source is None:
                continue
            ref = (_SOURCES, need.source)
            if ref in draft.missing:
                draft.warnings.append(f"{need.app} doesn't run: {_named([ref])} was deleted")
                continue
            owner = draft.strangers.get(_key(ref))
            if owner is not None:
                why = f"is of pack {owner!r}: name that pack in needs.packs"
            elif need.source not in self._view.list(_SOURCES):
                why = "isn't there"
            elif need.source not in self._apps.sources_for(need.app):
                why = "runs without it"
            else:
                if (idle := self._apps.not_running(need)) is not None:
                    draft.warnings.append(f"{need.app} doesn't run for {_named([ref])}: {idle}")
                continue
            raise PackChangeError(
                "pack_needs_unmet",
                f"it needs {need.app} for {_named([ref])}, which {why}",
                [ref] if owner is None else [ref, (RECORD_CLASS, owner)],
            )

    def _refuse_app_losses(self, pack: str, met: Sequence[tuple[str, AppNeed]]) -> None:
        """Refuse to take an app from a source that another pack needs it for."""
        # A source deleted is for _refuse_orphans to name.
        left = set(self._view.list(_SOURCES))
        for other, need in met:
            if need.source not in left or need.source in self._apps.sources_for(need.app):
                continue
            ref = (_SOURCES, need.source)
            raise PackChangeError(
                "pack_in_use",
                f"pack {pack!r} would leave {_named([ref])} without {need.app}, which pack "
                f"{other!r} needs",
                [ref, (RECORD_CLASS, other)],
            )

    def _settle_order(self, draft: _Draft) -> None:
        """Put each source made first in the receiver's rule order, and take each deleted one out.

        A source the pack had keeps its place, which an operator may have given it.
        """
        sources = [change for change in draft.objects if change.kind == _SOURCES]
        made = [change.name for change in sources if change.action is Action.CREATE]
        deleted = [change.name for change in sources if change.action is Action.DELETE]
        if not made and not deleted:
            return
        try:
            order = RuleOrder.model_validate(self._view.find(SETTINGS_CLASS, ORDER_SETTING) or {})
        except STORED_YAML_ERRORS:
            draft.warnings.append("The receiver's rule order can't be read, so it stays as it is")
            return
        after = reordered(order, made, deleted)
        if after == order:
            return
        if after == RuleOrder():
            draft.deletions.append((SETTINGS_CLASS, ORDER_SETTING))
        else:
            doc = after.model_dump(mode="json", by_alias=True)
            draft.writes.append((SETTINGS_CLASS, ORDER_SETTING, doc))

    def _settle_console(
        self, items: Sequence[PackItem], installed: InstallRecord | None, draft: _Draft
    ) -> None:
        """Plan the dashboards and saved searches, which go to the console after the commit."""
        shown = [item for item in items if item.kind in CONSOLE_KINDS]
        if shown and not self._has_console:
            draft.warnings.append(
                "Nothing shows the pack's dashboards: the dashboard service isn't deployed"
            )
        there = {_key((_SOURCES, name)) for name in self._console_sources()} if shown else set()
        mine = installed.hashes if installed is not None else {}
        deleted = self._deleted_sources(installed) - {_key(ref) for ref in draft.deletions}
        for item in shown:
            if problem := console_problem(item):
                raise ContentRefusedError(item, problem)
            ref = (item.kind, item.name)
            reads = {_key((_SOURCES, name)) for name in sources_read(item.doc)}
            lost = reads - there
            if unknown := lost - deleted:
                raise ContentRefusedError(
                    item, f"it reads {_named(unknown)}, and the console has no such source"
                )
            if lost:
                draft.lost |= {name for _, name in reads}
                draft.warnings.append(
                    f"{_named([ref])} isn't shown: it reads {_named(lost)}, which an operator "
                    "deleted"
                )
                if ref in mine:
                    draft.objects.append(ObjectChange(*ref, Action.DELETE))
                continue
            self._refuse_strangers(item, reads, draft)
            held = console_object(item)
            now, written = content_hash(held.doc, ()), mine.get(ref)
            action = Action.CREATE if written is None else Action.UPDATE
            draft.console.append(held)
            draft.owned.append(OwnedObject(kind=item.kind, id=item.name, hash=now))
            draft.objects.append(ObjectChange(*ref, Action.UNCHANGED if now == written else action))

    def _deleted_sources(self, installed: InstallRecord | None) -> set[Ref]:
        """Return each source the pack had or read when last installed that is gone."""
        if installed is None:
            return set()
        read = {name for held in installed.console for name in sources_read(held.doc)}
        known = {ref for ref in installed.hashes if ref[0] == _SOURCES}
        known |= {(_SOURCES, name) for name in read.union(installed.lost_sources)}
        left = {_key((_SOURCES, name)) for name in self._view.list(_SOURCES)}
        return {_key(ref) for ref in known} - left

    @staticmethod
    def _refuse_strangers(item: PackItem, reads: Collection[Ref], draft: _Draft) -> None:
        """Refuse an object that reads another pack's, unless this pack needs that one."""
        for ref in sorted(draft.strangers.keys() & {_key(read) for read in reads}):
            raise ContentRefusedError(
                item,
                f"it reads {_named([ref])}, which is of pack {draft.strangers[ref]!r}: name that "
                "pack in needs.packs",
            )

    def _drop_all(
        self,
        pack: str,
        gone: Mapping[Ref, str],
        draft: _Draft,
        was: Sequence[str] = (),
        target: Target | None = None,
    ) -> None:
        """Plan the end of the pack's hold on each object, its apps left to :meth:`_drop_apps`.

        One an operator edited stays, and leaves the orgs that *target* no longer has.
        """
        # What isn't the pack's any more gains none.
        if target is not None:
            left = tuple(org for org in target.orgs if org in was)
            target = replace(target, orgs=left, released=True)
        for ref, written in gone.items():
            if ref[0] in CONSOLE_KINDS:
                # The console keeps the copy an operator edited.
                draft.objects.append(ObjectChange(*ref, Action.DELETE))
            elif ref[0] != self._apps.name:
                self._drop(pack, ref, written, draft)
                stored = self._look(ref)
                if target is None or stored is None or self._held_elsewhere(pack, ref):
                    continue
                if stored.doc is None:
                    self._refuse_stuck_org(ref, was, target)
                    continue
                moved = self._kinds[ref[0]].follow(ref[1], stored.doc, was, target)
                if canonical(moved) != canonical(stored.doc):
                    draft.writes.append((*ref, self._stage(ref, moved)))

    @staticmethod
    def _refuse_stuck_org(ref: Ref, was: Sequence[str], target: Target) -> None:
        """Refuse to take an org off an object that names orgs and can't be read."""
        if ref[0] in KINDS_NAMING_ORGS and set(was) - set(target.orgs):
            raise PackChangeError(
                "pack_in_use",
                f"{ref[0]}/{ref[1]} can't be read, so pack {target.pack!r} can't take an org "
                "off it: mend it first",
                [ref],
            )

    def _drop_apps(self, pack: str, gone: Mapping[Ref, str], draft: _Draft) -> None:
        """Plan the end of the pack's hold on its apps, once its sources are staged as gone."""
        others = [record for record in self._records.values() if record.name != pack]
        for ref, written in gone.items():
            if ref[0] != self._apps.name:
                continue
            service = self._apps.service(ref[1])
            needed = {need.app for other in others for need in other.apps}
            if service in needed or self._apps.sources_for(service):
                draft.objects.append(ObjectChange(*ref, Action.RELEASE))
            else:
                self._drop(pack, ref, written, draft)

    def _look(self, ref: Ref) -> StoredObject | None:
        """Read an object of any kind the deploy repo holds, None where it is gone."""
        overlay = ref[0] == self._apps.name
        paths = self._apps.engine_paths(ref[1]) if overlay else self._kinds[ref[0]].engine_paths
        return read_object(self._view, ref, paths)

    def _held_elsewhere(self, pack: str, ref: Ref) -> bool:
        """Whether another pack's record lists the object."""
        return any(ref in r.hashes for r in self._records.values() if r.name != pack)

    def _drop(self, pack: str, ref: Ref, written: str, draft: _Draft) -> None:
        """Plan the end of the pack's hold on an object it no longer has."""
        stored = self._look(ref)
        if stored is None:
            draft.objects.append(ObjectChange(*ref, Action.MISSING))
            return
        # They go in the same commit, so an edit of one made meanwhile is a conflict.
        own = self._apps.own_files(ref[1]) if ref[0] == _SOURCES else []
        edited = stored.hash != written or any(map(self._apps.authored, own))
        if edited or self._held_elsewhere(pack, ref):
            draft.objects.append(ObjectChange(*ref, Action.RELEASE))
            return
        for going in (ref, *((self._apps.name, name) for name in own)):
            self._view.unstage(*going)
            draft.deletions.append(going)
            draft.objects.append(ObjectChange(*going, Action.DELETE))
        if ref[0] == FEEDS:
            held = [file for file in feed_files(self._view, ref[1]) if file != ref]
            draft.deletions += held
            if chosen := [name for kind, name in held if kind == CHOICES]:
                draft.warnings.append(
                    f"the rule choices made on feed {ref[1]!r} are deleted with it: "
                    f"{', '.join(sorted(chosen))}"
                )

    def _check_needs(self, pack: Pack, draft: _Draft) -> None:
        needs = pack.manifest.needs
        missing = sorted(set(needs.packs) - set(self._records))
        if missing:
            raise PackChangeError(
                "pack_needs_unmet",
                f"pack {pack.manifest.name!r} needs the packs {', '.join(missing)} installed first",
                [(RECORD_CLASS, name) for name in missing],
            )
        self._refuse_cycle(pack)
        if not needs.dfe:
            return
        try:
            running = Version(Version(self._stack or "").base_version)
        except InvalidVersion:
            draft.warnings.append(
                f"The pack needs DFE {needs.dfe}, and the running version isn't known, "
                "so that wasn't checked"
            )
            return
        if running not in SpecifierSet(needs.dfe):
            raise PackChangeError(
                "pack_needs_unmet",
                f"pack {pack.manifest.name!r} needs DFE {needs.dfe}, and this is {self._stack}",
            )

    def _refuse_cycle(self, pack: Pack) -> None:
        """Refuse a need that leads back to the pack, since then neither could be removed."""
        name, found = pack.manifest.name, set(pack.manifest.needs.packs)
        waiting = list(found)
        while waiting:
            needed = self._records.get(waiting.pop())
            further = set(needed.needs) - found if needed is not None else set()
            found |= further
            waiting.extend(further)
        if name in found:
            raise PackChangeError(
                "pack_needs_unmet", f"pack {name!r} would need a pack that needs it"
            )

    def _refuse_taken(self, pack: str, items: Sequence[PackItem], mine: Mapping[Ref, str]) -> None:
        """Refuse to take over an object that is already there, in any case of its name."""
        owners = {
            (ref[0], ref[1].casefold()): record.name
            for record in self._records.values()
            if record.name != pack
            for ref in record.hashes
        }
        taken: dict[Ref, str] = {}
        for kind in self._kinds:
            stored = {name.casefold() for name in self._view.list(kind)}
            for item in items:
                if item.kind != kind or (kind, item.name) in mine:
                    continue
                key = (kind, item.name.casefold())
                owner = owners.get(key)
                if owner is not None or key[1] in stored:
                    taken[kind, item.name] = f" (pack {owner!r})" if owner else ""
        if taken:
            listed = ", ".join(f"{k}/{name}{by}" for (k, name), by in sorted(taken.items()))
            raise PackChangeError(
                "pack_object_taken",
                f"pack {pack!r} can't have these objects, which are already there: {listed}",
                taken,
            )

    def _refuse_orphans(self, pack: str, dropped: Sequence[Ref]) -> None:
        """Refuse to delete an object that something left in the deploy repo reads, or may read."""
        # One whose name only changed case is still there for what finds it in any case.
        left = {_key((kind, name)) for kind in self._kinds for name in self._view.list(kind)}
        going = {_key(ref) for ref in dropped} - left
        users: dict[Ref, set[Ref]] = {}

        def note(user: Ref, reads: Iterable[Ref]) -> None:
            if used := {ref for ref in reads if ref in dropped or _key(ref) in going}:
                users.setdefault(user, set()).update(used)

        readable: set[str] = set()
        for kind in self._kinds.values():
            # A kind reads itself and those ahead of it.
            readable.add(kind.name)
            for name in self._view.list(kind.name):
                try:
                    doc = self._view.find(kind.name, name) or {}
                    note((kind.name, name), kind.reads(name, doc))
                except (ContentRefusedError, *STORED_YAML_ERRORS) as exc:
                    if not any(ref[0] in readable for ref in dropped):
                        continue
                    raise PackChangeError(
                        "pack_in_use",
                        f"{kind.name}/{name} can't be read, so pack {pack!r} can't tell whether "
                        "it uses what would be deleted: mend or delete it first",
                        [(kind.name, name)],
                    ) from exc
        for record in self._records.values():
            if record.name == pack:
                continue
            note((RECORD_CLASS, record.name), [(_SOURCES, n.source or "") for n in record.apps])
            for held in record.console:
                note((held.kind, held.id), [(_SOURCES, name) for name in sources_read(held.doc)])
        if users:
            listed = "; ".join(f"{k}/{n} reads {_named(used)}" for (k, n), used in users.items())
            raise PackChangeError(
                "pack_in_use",
                f"pack {pack!r} would delete objects that are still in use: {listed}",
                users,
            )
