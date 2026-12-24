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

A transform's programs are derived too: the source's version carries them. The
other files an operator put into an instance's file sets are not, so removing an
instance for a source that still exists keeps them in a parked copy the next
deploy of that instance restores. A deleted source takes its parked copy with it.
"""

import contextlib
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Literal

from scalo.logger import logger

from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ResourceNotFoundError
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.source.reader import SourceReader, SourceSnapshot

from . import appconfig, catalogue, files, instances, routing
from .instances import AppInstance

DerivedAction = Literal["deploy", "sync", "remove", "forget"]

ENGINE_ACTOR = "dfe-engine"

PARK_SUMMARY = "park authored files"
UNPARK_SUMMARY = "drop parked files"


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


def _moved_instances(changes: Sequence[DerivedChange]) -> set[str]:
    """The sources the plan takes off one app and puts on another."""
    removed = {change.app.instance for change in changes if change.action == "remove"}
    written = {change.app.instance for change in changes if change.action in ("deploy", "sync")}
    return removed & written


def moves_an_instance(changes: Sequence[DerivedChange]) -> bool:
    """Whether the plan takes a source off one app and puts it on another."""
    return bool(_moved_instances(changes))


def one_commit(
    gc: GitCrud,
    changes: Sequence[DerivedChange],
    actor: str,
    trailers: Mapping[str, str] | None = None,
) -> AbstractContextManager[None]:
    """Land a move's writes together, so a failure part way leaves every overlay as it was.

    Half a move leaves both apps running a source, or neither. Any other plan keeps one
    commit per write.
    """
    if not moves_an_instance(changes):
        return contextlib.nullcontext()
    context = CommitContext(
        ctype="cfg",
        scope="apps",
        summary="sync apps with the sources",
        actor=actor,
        role="helmvars:write",
        trailers_extra=dict(trailers or {}),
    )
    return gc.batch(build_message(context))


def plan(
    gc: GitCrud, registry: SourceReader, settings: Any, *, tenancy: Tenancy
) -> list[DerivedChange]:
    """Every overlay write that brings the deploy repo into step with the sources and tenancy."""
    # Every compile below reads the sources, so each is read and parsed once.
    registry = SourceSnapshot(registry)
    deployed = instances.list_instances(gc)
    docs = {app: instances.read_overlay(gc, app) for app in deployed}
    changes: list[DerivedChange] = []

    for app, doc in docs.items():
        desc = app.descriptor
        if not desc.has_compiled_routing or desc.routing_is_per_instance:
            continue
        if routing.sync(desc, doc, registry, settings, tenancy=tenancy):
            changes.append(DerivedChange(app, "sync", doc))

    # An instance runs only for a source that is active AND deployed: before the
    # deploy there is no table for its records to land in.
    live = [s for s in registry.get_all_sources(states=("active",)) if s.deployed_version]
    known = {s.source for s in registry.get_all_sources()}
    parked = {
        app: gc.get(instances.HELMVARS_CLASS, app.parked_name) for app in instances.list_parked(gc)
    }
    for desc in catalogue.instance_routed_apps():
        existing = {app.instance: app for app in deployed if app.service == desc.service}
        wanted: dict[str, dict[str, Any]] = {}
        for source in live:
            try:
                compiled = routing.compile_for(
                    desc, registry, settings, instance=source.source, tenancy=tenancy
                )
            except routing.RoutingNotApplicableError:
                continue
            wanted[source.source] = compiled

        for name, compiled in wanted.items():
            if name in existing:
                doc = docs[existing[name]]
                if routing.sync_compiled(desc, doc, compiled):
                    changes.append(DerivedChange(existing[name], "sync", doc))
                continue
            app = instances.instance_of(desc.service, name)
            doc = instances.initial_overlay(app)
            routing.apply(desc, doc, compiled)
            kept = parked.get(app)
            if kept is not None:
                files.restore_authored_content(desc.files, doc, kept)
            changes.append(DerivedChange(app, "deploy", doc, unpark=kept is not None))

        for name, app in existing.items():
            if name in wanted:
                continue
            # A deleted source takes its authored files with it.
            authored = files.parkable_content(desc, docs[app]) if name in known else {}
            changes.append(
                DerivedChange(app, "remove", None, park=authored or None, unpark=app in parked)
            )

    for app in parked:
        if app.instance not in known:
            changes.append(DerivedChange(app, "forget", None, unpark=True))

    return changes


def reconcile(
    gc: GitCrud,
    registry: SourceReader,
    settings: Any,
    actor: str = ENGINE_ACTOR,
    *,
    tenancy: Tenancy,
) -> list[str]:
    """Apply the plan straight to the tracked branch and report each write.

    Derived state is never hand-authored, so it takes no review: this is the
    same commit shape the API makes, signed by the engine rather than a user.
    """
    done: list[str] = []
    changes = plan(gc, registry, settings, tenancy=tenancy)
    moved = _moved_instances(changes)
    with one_commit(gc, changes, actor):
        for change in changes:
            message = _message(change.app, change.summary, actor)
            name = change.app.overlay_name
            if change.action == "forget":
                drop_parked(gc, change.app, actor)
            elif change.action == "remove":
                keep_parked(gc, change, actor)
                gc.delete(instances.HELMVARS_CLASS, name, actor, message=message)
            else:
                doc = change.doc or {}
                try:
                    gc.put(instances.HELMVARS_CLASS, name, doc, actor, message=message)
                except appconfig.SharedInstanceConflictError as exc:
                    if change.app.instance in moved:
                        # Skipping it would commit the removal without its replacement.
                        raise
                    # The deploy repo kept the overlay, so the shared container runs as it did.
                    logger.warning("an app overlay was not written", app=name, reason=str(exc))
                    continue
                if change.unpark:
                    drop_parked(gc, change.app, actor)
            done.append(change.describe())
    return done


def _message(app: AppInstance, summary: str, actor: str) -> str:
    scope, subject = instances.fit_subject(app, summary)
    return build_message(
        CommitContext(ctype="cfg", scope=scope, summary=subject, actor=actor, role="helmvars:write")
    )


def keep_parked(gc: GitCrud, change: DerivedChange, actor: str) -> None:
    """Write the parked copy a removal keeps, or drop a stale one, ahead of the removal itself.

    Committed straight to the tracked branch whatever the overlay write's routing: the
    copy deploys nothing, and holds only what the overlay already carried.
    """
    if change.park:
        gc.put(
            instances.HELMVARS_CLASS,
            change.app.parked_name,
            change.park,
            actor,
            message=_message(change.app, PARK_SUMMARY, actor),
        )
    elif change.unpark:
        drop_parked(gc, change.app, actor)


def drop_parked(gc: GitCrud, app: AppInstance, actor: str) -> None:
    """Delete the instance's parked copy, where another write has not already."""
    try:
        gc.delete(
            instances.HELMVARS_CLASS,
            app.parked_name,
            actor,
            message=_message(app, UNPARK_SUMMARY, actor),
        )
    except ResourceNotFoundError:
        return
