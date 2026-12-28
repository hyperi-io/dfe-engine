#  Project:      dfe-engine
#  File:         appmgmt/derived.py
#  Purpose:      Keep the deploy repo's derived app state in step with the sources
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the sources imply about deployed apps, applied on every source change.

Two things in the deploy repo are DERIVED from the source definitions and the
orgs and must never be authored by hand:

- The routing block of every stack-scoped app (the receiver's rules and ingest
  bindings, the loader's table map, the archiver's topic list). A source deploy
  that does not push it leaves the receiver on built-in defaults, routing every
  event to the default topic.
- The instances of every instance-scoped app: a fetcher per fetcher-based
  source, a transform per source that names one. An active, deployed source the
  app has something to do for means an instance named for it exists with the
  source's block compiled in. Anything else means no instance. Which apps those
  are is the manifest's to say, so a new one is a manifest edit.

``plan`` reads the deploy repo and the sources and lists the overlay writes that
bring the two into step. It never writes: the API applies each change through
the governed write path so review routing and audit stay where they are.
``reconcile`` applies the plan as the engine itself, at startup: a fresh deploy
seeds every default app with no routing at all, and until the main flow is
compiled in, a receiver with no destination refuses to start.

The files an operator authored into an instance's file sets are not derived, so
removing an instance for a source that still exists keeps them in a parked copy
the next deploy of that instance restores. A deleted source takes its parked copy
with it.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from scalo.logger import logger

from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ResourceNotFoundError
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.source.models import Source
from dfe_engine.source.reader import SourceReader, SourceSnapshot
from dfe_engine.source.registry import SourceUnreadableError
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

from . import appconfig, catalogue, files, instances, routing
from .instances import AppInstance

DerivedAction = Literal["deploy", "sync", "remove", "forget"]

ENGINE_ACTOR = "dfe-engine"

PARK_SUMMARY = "park authored files"
UNPARK_SUMMARY = "drop parked files"


class StoredSources(SourceReader, Protocol):
    """A reader that can also name a source whose definition no longer parses."""

    def stored_names(self) -> list[str]:
        """Return the name of every source main stores."""
        ...


@dataclass(frozen=True, slots=True)
class DerivedChange:
    """One overlay write the sources call for."""

    app: AppInstance
    action: DerivedAction
    doc: dict[str, Any] | None
    """The overlay to commit, and None for a removal or a forget."""

    park: dict[str, Any] | None = None
    """For a removal, the authored files to keep in the instance's parked copy."""

    unpark: bool = False
    """Whether the instance's parked copy goes with this change."""

    @property
    def summary(self) -> str:
        """The commit summary for this change."""
        return {
            "deploy": "deploy instance",
            "sync": "sync routing",
            "remove": "undeploy instance",
            "forget": UNPARK_SUMMARY,
        }[self.action]

    def describe(self) -> str:
        """One line for a report: ``dfe-fetcher/okta-audit: deploy instance``."""
        return f"{self.app.service}/{self.app.instance}: {self.summary}"


def plan(
    gc: GitCrud,
    registry: StoredSources,
    settings: Any,
    *,
    tenancy: Tenancy,
    has_table: Callable[[Source], bool | None] = lambda _source: True,
    problems: list[str] | None = None,
) -> list[DerivedChange]:
    """Every overlay write that brings the deploy repo into step with the sources and tenancy.

    A source that *has_table* says has none yet is added to no overlay. Where a source can't
    be read, or its table can't be looked up, the overlays it could be in stay as they are.
    So does an overlay that can't be read. Each is added to *problems*.
    """
    problems = [] if problems is None else problems
    stored = set(registry.stored_names())
    # Every compile below reads the sources, so each is read and parsed once.
    sources = SourceSnapshot(registry)
    readable = sources.get_all_sources()
    unsure = stored - {s.source for s in readable}
    problems += [f"source {name} can't be read" for name in sorted(unsure)]
    unmade: set[str] = set()
    for source in readable:
        made = not source.deployed_version or has_table(source)
        if made is None:
            unsure.add(source.source)
            problems.append(f"source {source.source}: its table can't be looked up")
        elif not made:
            unmade.add(source.source)
    ready = SourceSnapshot(sources, without=unmade | unsure)

    deployed = instances.list_instances(gc)
    docs = _overlays(gc, {app: app.overlay_name for app in deployed}, problems)
    changes: list[DerivedChange] = []
    for app, doc in docs.items():
        desc = app.descriptor
        if unsure or not desc.has_compiled_routing or desc.routing_is_per_instance:
            continue
        if routing.sync(desc, doc, ready, settings, tenancy=tenancy):
            changes.append(DerivedChange(app, "sync", doc))

    # An instance runs only for a source that is active AND deployed: before the
    # deploy there is no table for its records to land in.
    live = [s for s in ready.get_all_sources(states=("active",)) if s.deployed_version]
    parked_apps = instances.list_parked(gc)
    parked = _overlays(gc, {app: app.parked_name for app in parked_apps}, problems)
    for desc in catalogue.instance_routed_apps():
        existing = {app.instance: app for app in deployed if app.service == desc.service}
        wanted: dict[str, dict[str, Any]] = {}
        kept_as_is = unmade | unsure
        for source in live:
            try:
                compiled = routing.compile_for(
                    desc, ready, settings, instance=source.source, tenancy=tenancy
                )
            except routing.RoutingNotApplicableError:
                continue
            except SourceUnreadableError:
                # It routes to one that isn't ready.
                kept_as_is.add(source.source)
                continue
            wanted[source.source] = compiled

        for name, compiled in wanted.items():
            app = instances.instance_of(desc.service, name)
            deploying = name not in existing
            if (not deploying and app not in docs) or (app in parked_apps and app not in parked):
                continue
            doc = instances.initial_overlay(app) if deploying else docs[app]
            routed = routing.sync_compiled(desc, doc, compiled)
            restored = app in parked and _unpark(desc, doc, parked[app])
            if deploying or routed or restored:
                action: DerivedAction = "deploy" if deploying else "sync"
                changes.append(DerivedChange(app, action, doc, unpark=restored))
            elif app in parked:
                if files.authored_content(desc.files, doc) == parked[app]:
                    changes.append(DerivedChange(app, "forget", None, unpark=True))
                else:
                    problems.append(f"{app.parked_name}: the running app has other files")

        for name, app in existing.items():
            if name in wanted or name in kept_as_is or app not in docs:
                continue
            # A deleted source takes its authored files with it.
            authored = files.authored_content(desc.files, docs[app]) if name in stored else {}
            changes.append(
                DerivedChange(app, "remove", None, park=authored or None, unpark=app in parked)
            )

    for app in parked_apps:
        if app.instance not in stored:
            changes.append(DerivedChange(app, "forget", None, unpark=True))

    return changes


def _overlays(
    gc: GitCrud, names: dict[AppInstance, str], problems: list[str]
) -> dict[AppInstance, dict[str, Any]]:
    """Read each overlay by its name, adding one that can't be read to *problems*."""
    docs: dict[AppInstance, dict[str, Any]] = {}
    for app, name in names.items():
        try:
            docs[app] = gc.get(instances.HELMVARS_CLASS, name)
        except (ResourceNotFoundError, *STORED_YAML_ERRORS) as exc:
            logger.warning("app overlay not readable", overlay=name, error=str(exc))
            problems.append(f"{name} can't be read")
    return docs


def _unpark(desc: catalogue.AppDescriptor, doc: dict[str, Any], kept: dict[str, Any]) -> bool:
    """Restore *kept* into an overlay with no authored files of its own, and say whether it did."""
    if files.authored_content(desc.files, doc):
        return False
    files.restore_authored_content(desc.files, doc, kept)
    return True


def reconcile(
    gc: GitCrud,
    registry: StoredSources,
    settings: Any,
    actor: str = ENGINE_ACTOR,
    *,
    tenancy: Tenancy,
    has_table: Callable[[Source], bool | None] = lambda _source: True,
) -> list[str]:
    """Apply the plan straight to the tracked branch and report each write.

    Derived state is never hand-authored, so it takes no review: this is the
    same commit shape the API makes, signed by the engine rather than a user.

    Raises:
        ConcurrencyConflictError: Main moved since the plan was read, so the rest waits.
    """
    done: list[str] = []
    head = gc.head_revision()
    for change in plan(gc, registry, settings, tenancy=tenancy, has_table=has_table):
        message = _message(change.app, change.summary, actor)
        name = change.app.overlay_name
        if change.action == "forget":
            head = drop_parked(gc, change.app, actor, head)
        elif change.action == "remove":
            head = keep_parked(gc, change, actor, head)
            written = gc.delete(
                instances.HELMVARS_CLASS, name, actor, message=message, base_revision=head
            )
            head = written.commit_sha or head
        else:
            try:
                written = gc.put(
                    instances.HELMVARS_CLASS,
                    name,
                    change.doc or {},
                    actor,
                    message=message,
                    base_revision=head,
                )
            except appconfig.SharedInstanceConflictError as exc:
                # The deploy repo kept the overlay, so the shared container runs as it did.
                logger.warning("an app overlay was not written", app=name, reason=str(exc))
                continue
            head = written.commit_sha or head
            if change.unpark:
                head = drop_parked(gc, change.app, actor, head)
        done.append(change.describe())
    return done


def _message(app: AppInstance, summary: str, actor: str) -> str:
    scope, subject = instances.fit_subject(app, summary)
    return build_message(
        CommitContext(ctype="cfg", scope=scope, summary=subject, actor=actor, role="helmvars:write")
    )


def keep_parked(
    gc: GitCrud, change: DerivedChange, actor: str, base: str | None = None
) -> str | None:
    """Write the parked copy a removal keeps, or drop a stale one, ahead of the removal itself.

    Committed straight to the tracked branch whatever the overlay write's routing: the
    copy deploys nothing, and holds only what the overlay already carried.

    Returns:
        The head it left, *base* where there was nothing to write.
    """
    if change.park:
        written = gc.put(
            instances.HELMVARS_CLASS,
            change.app.parked_name,
            change.park,
            actor,
            message=_message(change.app, PARK_SUMMARY, actor),
            base_revision=base,
        )
        return written.commit_sha or base
    return drop_parked(gc, change.app, actor, base) if change.unpark else base


def drop_parked(gc: GitCrud, app: AppInstance, actor: str, base: str | None = None) -> str | None:
    """Delete the instance's parked copy, where another write has not already.

    Returns:
        The head it left, *base* where there was no copy.
    """
    try:
        written = gc.delete(
            instances.HELMVARS_CLASS,
            app.parked_name,
            actor,
            message=_message(app, UNPARK_SUMMARY, actor),
            base_revision=base,
        )
    except ResourceNotFoundError:
        return base
    return written.commit_sha or base
