#  Project:      dfe-engine
#  File:         feeds/rule_pass.py
#  Purpose:      Turn the inputs on main into generated rules and hunts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The pass: work out the change, commit it, count one batch, and again until done.

A commit names the revision it was worked out from, so a pass that lost the race reads
main again. A pass killed anywhere leaves main as one of its commits left it, and the
next one carries on from there.
"""

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum
from typing import Any

from scalo.logger import logger

from dfe_engine.feeds.change import (
    Change,
    Count,
    Decision,
    Inputs,
    Outputs,
    ResultKey,
    SourceIn,
    Trial,
    is_hunt_whole,
    is_rule_whole,
    is_version_whole,
    work_out,
)
from dfe_engine.feeds.lease import Held, Lease, LeaseLostError
from dfe_engine.feeds.store import (
    CATALOGUE,
    CHOICES,
    FEEDS,
    GROUPS,
    HUNTS,
    RULES,
    listed,
    read_feed_files,
)
from dfe_engine.feeds.trial import Trials, TrialUnavailableError
from dfe_engine.feeds.types import FeedType, SourceView
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ConcurrencyConflictError, GitCrud, ResourceNotFoundError
from dfe_engine.gitcrud.routing import WritePosture, route_write
from dfe_engine.hunts.rule_names import GENERATED_HUNT_PREFIX, is_feed_rule, is_generated_hunt
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

_ACTOR = "feeds"
_ROLE = "feeds:write"
# A round commits or counts something, so more than this is a change that never settles.
_MOST_ROUNDS = 1000
# The commit body names no more turned-on rules than this.
_MOST_LISTED = 200


class PassState(StrEnum):
    """How a pass ended."""

    DONE = "done"
    SKIPPED = "skipped"
    STOPPED = "stopped"
    BUSY = "busy"


@dataclass(frozen=True, slots=True)
class PassResult:
    """What a pass came to.

    Attributes:
        state: How it ended.
        detail: Why it stopped.
        commits: The commits it made.
        decisions: What waits, as it ended.
    """

    state: PassState
    detail: str = ""
    commits: int = 0
    decisions: tuple[Decision, ...] = ()


class PassStoppedError(Exception):
    """Something the pass reads can't be read, so it writes nothing."""


@dataclass(frozen=True, slots=True)
class Sources:
    """The sources a rule can bind to.

    Attributes:
        views: Each source with a table of its own, by name.
        blocked: Each one whose table can't be worked out, and why. Nothing of it is written.
        left_out: Each one no rule is written for, and why. Its rules are removed.
    """

    views: Mapping[str, SourceView]
    blocked: Mapping[str, str] = field(default_factory=dict)
    left_out: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PassDeps:
    """What a pass runs on.

    Attributes:
        sources: The sources a rule can bind to, raising PassStoppedError for one unreadable.
        orgs: Every org's tenant ids, raising PassStoppedError where an org can't be read.
        follow: Brings the schedule and results tables into step with the named hunts.
        cron: The schedule a new hunt starts with.
        today: The day a count is taken and retried by.
    """

    crud: GitCrud
    posture: WritePosture
    types: Mapping[str, FeedType]
    trials: Trials
    sources: Callable[[], Sources]
    orgs: Callable[[], Mapping[str, tuple[str, ...]]]
    follow: Callable[[list[str]], None]
    lease: Lease
    cron: str
    today: Callable[[], date]


@dataclass(frozen=True, slots=True)
class _Snapshot:
    head: str | None
    # What was read, taken with it so a change that lands later is never in it.
    signature: str
    sources: Sources
    inputs: Inputs
    outputs: Outputs


@dataclass(frozen=True, slots=True)
class _Finished:
    """What a finished pass read, to tell whether the next has anything to do."""

    signature: str
    day: date
    retries: bool
    waiting: tuple[tuple[str, frozenset[str]], ...]


class RulePass:
    """The passes of one engine."""

    def __init__(self, deps: Callable[[], PassDeps], *, follow_seconds: float = 3600) -> None:
        self._deps = deps
        self._follow_seconds = follow_seconds
        self._finished: _Finished | None = None
        # How many times something besides main has changed.
        self._generation = 0
        # The hunts last followed, and when.
        self._followed: tuple[str, float] | None = None
        self._stopping = threading.Event()

    def stop(self) -> None:
        """End a pass that is running before its next commit or trial statement."""
        self._stopping.set()

    def run(self) -> PassResult:
        """Run one pass under its lease. It blocks."""
        deps = self._deps()
        try:
            with deps.lease("feeds_pass") as held:
                if held is None:
                    return PassResult(PassState.BUSY, "another engine is running it")
                result = self._run(deps, held)
        except (PassStoppedError, TrialUnavailableError, LeaseLostError) as exc:
            logger.warning("The feeds pass stopped", reason=str(exc))
            result = PassResult(PassState.STOPPED, str(exc))
        if not self._stopping.is_set():
            self._follow(deps)
        return result

    def decisions(self) -> tuple[Decision, ...]:
        """What waits, worked out from main as it is. It blocks.

        Raises:
            PassStoppedError: Something it reads can't be read.
            TrialUnavailableError: The sources can't be read at present.
        """
        deps = self._deps()
        snapshot = self._read(deps)
        return tuple(self._work_out(deps, snapshot, {}).decisions)

    def forget(self) -> None:
        """Work everything out again on the next run, as something besides main changed."""
        self._generation += 1

    def without_rules(self) -> dict[str, str]:
        """Each source no rule is written for, and why. It blocks.

        Raises:
            PassStoppedError: The sources can't be read.
        """
        deps = self._deps()
        sources = deps.sources()
        with _stops_if_unreadable(deps.crud), deps.crud.reading():
            _, blocked = _read_hunts(deps.crud, sources.views)
        return {**blocked, **sources.blocked, **sources.left_out}

    def _run(self, deps: PassDeps, held: Held) -> PassResult:
        with _stops_if_unreadable(deps.crud), deps.crud.reading():
            if not listed(deps.crud, FEEDS) and not _generated_hunts(deps.crud):
                return PassResult(PassState.SKIPPED)
        if self._nothing_new(deps):
            return PassResult(PassState.SKIPPED)

        def check() -> None:
            if self._stopping.is_set():
                raise PassStoppedError("the engine is shutting down")
            held.check()

        results: dict[ResultKey, Count] = {}
        commits = 0
        for _ in range(_MOST_ROUNDS):
            snapshot = self._read(deps)
            change = self._work_out(deps, snapshot, results)
            if change.writes:
                if deps.orgs() != snapshot.inputs.orgs:
                    continue
                check()
                try:
                    self._commit(deps, snapshot.head, change)
                except ConcurrencyConflictError:
                    continue
                commits += 1
                continue
            if change.trials:
                views = snapshot.sources.views
                results.update(self._count(deps, check, views, change.trials[0]))
                continue
            self._finished = self._note(deps, snapshot, change)
            return PassResult(PassState.DONE, commits=commits, decisions=tuple(change.decisions))
        raise PassStoppedError("the change never settled")

    def _work_out(
        self, deps: PassDeps, snapshot: _Snapshot, results: Mapping[ResultKey, Count]
    ) -> Change:
        return work_out(
            snapshot.inputs, snapshot.outputs, results, types=deps.types, cron=deps.cron
        )

    def _read(self, deps: PassDeps) -> _Snapshot:
        crud = deps.crud
        generation, sources, orgs = self._generation, deps.sources(), deps.orgs()
        tenants = sorted({tenant for held in orgs.values() for tenant in held})
        with _stops_if_unreadable(crud), crud.reading():
            head = crud.head_revision()
            signature = _signature(crud, generation, sources, orgs)
            files = read_feed_files(crud)
            if files.broken:
                raise PassStoppedError(
                    f"fix {', '.join(sorted(error.path for error in files.broken))} first"
                )
            rules, unreadable = _read_rules(crud)
            hunts, blocked = _read_hunts(crud, sources.views)
        blocked |= sources.blocked
        for source, why in blocked.items():
            logger.warning("A source's generated rules can't be written", source=source, why=why)
        seen = {
            name: SourceIn(view, deps.trials.ready(view, tenants) if tenants else frozenset())
            for name, view in sources.views.items()
            if name not in blocked
        }
        inputs = Inputs(
            feeds=files.feeds,
            groups=files.groups,
            choices=files.choices,
            items=files.items,
            fetched=files.fetched,
            sources=seen,
            orgs=orgs,
            today=deps.today().isoformat(),
        )
        outputs = Outputs(rules=rules, hunts=hunts, blocked=blocked, unreadable=unreadable)
        return _Snapshot(head, signature, sources, inputs, outputs)

    def _count(
        self,
        deps: PassDeps,
        check: Callable[[], None],
        sources: Mapping[str, SourceView],
        trial: Trial,
    ) -> dict[ResultKey, Count]:
        """Each rule's worst day per tenant over the trial's days."""
        worst: dict[tuple[str, str], int] = {}
        failed: dict[tuple[str, str], str] = {}
        today = deps.today()
        for back in range(trial.days, 0, -1):
            check()
            left = {(v, tenant) for v in trial.rules for tenant in trial.tenants} - failed.keys()
            if not left:
                break
            versions, tenants = {v for v, _ in left}, {tenant for _, tenant in left}
            day = deps.trials.count(
                {v: condition for v, condition in trial.rules.items() if v in versions},
                sources[trial.source],
                sorted(tenants),
                today - timedelta(days=back),
                check=check,
            )
            for version, missed in day.failed.items():
                failed.update({(version, tenant): why for tenant, why in missed.items()})
            for version, counts in day.matches.items():
                for tenant, matches in counts.items():
                    at = (version, tenant)
                    worst[at] = max(worst.get(at, 0), matches)
        return {
            (trial.source, version, trial.days, tenant): (
                Count(None, failed[version, tenant])
                if (version, tenant) in failed
                else Count(worst.get((version, tenant), 0))
            )
            for version in trial.rules
            for tenant in trial.tenants
        }

    def _commit(self, deps: PassDeps, head: str | None, change: Change) -> None:
        writes = [(RULES, name, doc) for name, doc in sorted(change.rules.items())]
        writes += [
            (HUNTS, f"{GENERATED_HUNT_PREFIX}{source}", doc)
            for source, doc in sorted(change.hunts.items())
        ]
        deletions = [(RULES, name) for name in change.removed_rules]
        deletions += [
            (HUNTS, f"{GENERATED_HUNT_PREFIX}{source}") for source in change.removed_hunts
        ]
        parts = [f"{len(change.rules)} rules written"]
        if change.removed_rules:
            parts.append(f"{len(change.removed_rules)} removed")
        message = build_message(
            CommitContext(
                ctype="cfg",
                scope="feeds",
                summary=", ".join(parts),
                actor=_ACTOR,
                role=_ROLE,
                base_revision=head or "",
            )
        )
        if change.turned_on:
            lines = [
                f"on: {name} for {org}"
                + (f", {matches} a day in its trial, not alerted" if matches else "")
                for name, org, matches in change.turned_on[:_MOST_LISTED]
            ]
            if len(change.turned_on) > _MOST_LISTED:
                lines.append(f"and {len(change.turned_on) - _MOST_LISTED} more")
            subject, rest = message.split("\n\n", 1)
            message = "\n\n".join([subject, "\n".join(lines), rest])
        route_write(
            gc=deps.crud,
            forge=deps.posture.forge,
            environment=deps.posture.environment,
            mode=deps.posture.mode,
            rbac_class=RULES,
            resource="feeds pass",
            actor=_ACTOR,
            title=message.splitlines()[0],
            body="",
            write=lambda branch: deps.crud.put_many(
                writes,
                _ACTOR,
                message,
                branch=branch,
                deletions=deletions,
                base_revision=head,
            ),
            follows_review=True,
        )

    def _nothing_new(self, deps: PassDeps) -> bool:
        last = self._finished
        if last is None:
            return False
        generation, sources = self._generation, deps.sources()
        if last.signature != _signature(deps.crud, generation, sources, deps.orgs()):
            return False
        if last.retries and last.day != deps.today():
            return False
        return not any(
            source in sources.views and deps.trials.ready(sources.views[source], sorted(tenants))
            for source, tenants in last.waiting
        )

    def _note(self, deps: PassDeps, snapshot: _Snapshot, change: Change) -> _Finished:
        waiting: dict[str, set[str]] = {}
        for decision in change.decisions:
            if decision.state == "waiting" and decision.org:
                tenants = snapshot.inputs.orgs.get(decision.org, ())
                waiting.setdefault(decision.source, set()).update(tenants)
        retries = any(
            d.state == "unmeasured" or (d.state == "version_waiting" and d.detail)
            for d in change.decisions
        )
        return _Finished(
            signature=snapshot.signature,
            day=deps.today(),
            retries=retries,
            waiting=tuple((source, frozenset(held)) for source, held in sorted(waiting.items())),
        )

    def _follow(self, deps: PassDeps) -> None:
        """Follow the generated hunts through, once when they change and then now and again."""
        crud = deps.crud
        try:
            with crud.reading():
                [tree] = crud.repo.tree_ids([crud.resource_class(HUNTS).directory])
                if self._followed is not None:
                    seen, at = self._followed
                    if seen == tree and time.monotonic() - at < self._follow_seconds:
                        return
                names = _generated_hunts(crud)
            if names or self._followed is not None:
                deps.follow(names)
                self._followed = (tree, time.monotonic())
        except Exception as exc:  # the next pass follows them again
            logger.warning("Generated hunts not followed", error=type(exc).__name__)


@contextmanager
def _stops_if_unreadable(crud: GitCrud) -> Generator[None]:
    """Stop the pass at a file or directory the disk won't give up.

    Raises:
        PassStoppedError: One can't be listed or opened.
    """
    try:
        yield
    except OSError as exc:
        at = os.path.relpath(exc.filename, crud.repo_path) if exc.filename else "the deploy repo"
        raise PassStoppedError(f"{at} can't be read: {exc.strerror}") from exc


def _signature(
    crud: GitCrud, generation: int, sources: Sources, orgs: Mapping[str, tuple[str, ...]]
) -> str:
    """A hash of everything a pass works from."""
    classes = (FEEDS, GROUPS, CHOICES, CATALOGUE, RULES, HUNTS)
    with crud.reading():
        trees = crud.repo.tree_ids([crud.resource_class(c).directory for c in classes])
    seen = {
        name: [view.database, view.table, sorted(view.columns), view.definition]
        + [dict(view.column_types)]
        for name, view in sources.views.items()
    }
    read = [trees, generation, seen, dict(sources.blocked), dict(orgs)]
    text = json.dumps(read, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _read_rules(crud: GitCrud) -> tuple[dict[str, dict[str, Any]], frozenset[str]]:
    """Every rule file that parses, and the names of the others.

    One that says it is the engine's and lacks what the engine writes is written again.
    """
    found: dict[str, dict[str, Any]] = {}
    unreadable = set()
    for name in listed(crud, RULES):
        try:
            doc = crud.get(RULES, name)
        except (*STORED_YAML_ERRORS, ResourceNotFoundError):
            unreadable.add(name)
            continue
        if is_feed_rule(doc):
            if not is_rule_whole(doc):
                continue
            if "next" in doc and not is_version_whole(doc["next"]):
                doc = {key: value for key, value in doc.items() if key != "next"}
        found[name] = doc
    return found, frozenset(unreadable)


def _generated_hunts(crud: GitCrud) -> list[str]:
    """The names of the hunts the engine wrote, less any that doesn't parse."""
    found = []
    for name in listed(crud, HUNTS):
        if not name.startswith(GENERATED_HUNT_PREFIX):
            continue
        try:
            if is_generated_hunt(name, crud.get(HUNTS, name)):
                found.append(name)
        except (*STORED_YAML_ERRORS, ResourceNotFoundError):
            continue
    return found


def _read_hunts(
    crud: GitCrud, sources: Mapping[str, SourceView]
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """The generated hunts by source, and the sources whose hunt can't be written."""
    hunts: dict[str, dict[str, Any]] = {}
    blocked: dict[str, str] = {}
    for name in listed(crud, HUNTS):
        source = name.removeprefix(GENERATED_HUNT_PREFIX)
        if source == name:
            continue
        try:
            doc = crud.get(HUNTS, name)
        except (*STORED_YAML_ERRORS, ResourceNotFoundError):
            why = "can't be read, so fix it there"
        else:
            if not is_generated_hunt(name, doc):
                why = "is a person's hunt, so make it again under another name"
            elif not is_hunt_whole(doc):
                why = "has an entry the engine doesn't write, so fix it there"
            else:
                hunts[source] = doc
                continue
        if source in sources:
            blocked[source] = f"hunts/{name} {why}"
    return hunts, blocked
