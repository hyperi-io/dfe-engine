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
from collections.abc import Callable, Generator, Hashable, Iterable, Mapping, Sequence
from concurrent.futures import Future, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum
from typing import Any, override

from scalo.logger import logger

from dfe_engine.derived_files import Unreadable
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
    tuning_refusals,
    work_out,
)
from dfe_engine.feeds.lease import Held, Lease, LeaseLostError
from dfe_engine.feeds.models import CatalogueItem
from dfe_engine.feeds.store import (
    CATALOGUE,
    CHOICES,
    FEEDS,
    GROUPS,
    HUNTS,
    RULES,
    SOURCES,
    TUNINGS,
    FeedFiles,
    listed,
    take_feed_files,
)
from dfe_engine.feeds.trial import Trials, TrialUnavailableError
from dfe_engine.feeds.types import Binding, FeedType, Item, SourceView, Tuning
from dfe_engine.feeds.upstream import failure_reason
from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
from dfe_engine.gitcrud.engine import ConcurrencyConflictError, GitCrud
from dfe_engine.gitcrud.routing import WritePosture, route_write
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.hunts.rule_names import GENERATED_HUNT_PREFIX, is_feed_rule, is_generated_hunt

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


class FeedsLoadingError(Exception):
    """A read gave up waiting for a work-out.

    Attributes:
        retry_after_seconds: When to ask again.
    """

    retry_after_seconds = 30

    def __init__(self) -> None:
        super().__init__("The rules are still loading after a restart")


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
        read_wait_seconds: The longest a read waits for a work-out.
        count_wait_seconds: The longest a count of what waits does.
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
    read_wait_seconds: float = 20
    count_wait_seconds: float = 1


@dataclass(frozen=True, slots=True)
class _Snapshot:
    head: str | None
    generation: int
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


@dataclass(frozen=True, slots=True)
class _Read:
    """What a read of what waits gave, with everything it was worked out from."""

    signature: str
    day: str
    ready: tuple[tuple[str, frozenset[str]], ...]
    decisions: tuple[Decision, ...]


class _Answers:
    """What the feed types said in one work-out, taken from the last while their inputs hold."""

    def __init__(self, kept: Mapping[Hashable, Any], generation: int) -> None:
        self._kept = kept
        self._generation = generation
        self._views: dict[str, str] = {}
        # Only what this work-out asked for, so what is kept can't grow.
        self.used: dict[Hashable, Any] = {}

    def view(self, source: SourceView) -> str:
        """A hash of all of *source* that a binding can depend on."""
        if (found := self._views.get(source.name)) is None:
            found = self._views[source.name] = _hashed([source.name, _seen(source)])
        return found

    def of[T](self, key: tuple[Hashable, ...], ask: Callable[[], T]) -> T:
        """The answer kept for *key*, else what *ask* gives, which is never None."""
        at = (self._generation, *key)
        if (found := self.used.get(at, self._kept.get(at))) is None:
            found = ask()
        self.used[at] = found
        return found


class _Remembering(FeedType):
    """A feed type that asks its own only what the last work-out didn't."""

    def __init__(self, name: str, feed_type: FeedType, answers: _Answers) -> None:
        self._name = name
        self._type = feed_type
        self._answers = answers

    @property
    @override
    def suffixes(self) -> tuple[str, ...]:
        return self._type.suffixes

    @override
    def parse(self, path: str, text: str) -> Sequence[Item]:
        return self._type.parse(path, text)

    @override
    def describe(self, body: str) -> Item:
        key = (self._name, "describe", body)
        return self._answers.of(key, lambda: self._type.describe(body))

    @override
    def touches(self, tuning: Tuning, item: Item) -> bool:
        return self._type.touches(tuning, item)

    @override
    def is_edited(self, block: Mapping[str, Any], where_clause: str) -> bool:
        return self._type.is_edited(block, where_clause)

    @override
    def bind(self, body: str, tunings: Sequence[Tuning], source: SourceView) -> Binding:
        key = (self._name, "bind", self._answers.view(source), body, tuple(tunings))
        return self._answers.of(key, lambda: self._type.bind(body, tunings, source))


class RulePass:
    """The passes of one engine."""

    def __init__(self, deps: Callable[[], PassDeps], *, follow_seconds: float = 3600) -> None:
        self._deps = deps
        self._follow_seconds = follow_seconds
        self._finished: _Finished | None = None
        # Held from reading main to keeping what was bound, by a read and a pass alike.
        self._working = threading.Lock()
        # The last work-out a read started.
        self._running: Future[_Read] | None = None
        self._starting = threading.Lock()
        # Each is replaced whole and never changed, so it is read with no lock.
        self._read_last: _Read | None = None
        self._answers: Mapping[Hashable, Any] = {}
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
        # Ahead of the lease, as each replica's feed pages list reviews from its own clone.
        self._fetch_reviews(deps)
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

    def _fetch_reviews(self, deps: PassDeps) -> None:
        """Bring the remote's review branches into this clone, where writes are reviewed."""
        if not deps.posture.holds_for_review:
            return
        try:
            with _stops_if_unreadable(deps.crud):
                if not listed(deps.crud, FEEDS):
                    return
            deps.crud.repo.branch_heads(bound="read")
        except (GitopsRemoteError, PassStoppedError) as exc:
            logger.warning("The feeds' review branches were not fetched", reason=_reason(exc))

    def decisions(self) -> tuple[Decision, ...]:
        """What waits, worked out from main as it is. It blocks.

        The last answer is given again while nothing it was worked out from has changed.
        A field map file changed on disk, as by a sync, shows within 30 s.

        Raises:
            FeedsLoadingError: The work-out ran longer than a read waits.
            PassStoppedError: Something it reads can't be read.
            TrialUnavailableError: The sources can't be read at present.
        """
        deps = self._deps()
        if (kept := self._kept_decisions(deps)) is not None:
            return kept
        until = time.monotonic() + deps.read_wait_seconds
        while True:
            work, started = self._work_in_hand(deps)
            if not wait([work], timeout=max(0, until - time.monotonic())).done:
                raise FeedsLoadingError
            found = work.result()
            # One already running may have read main before this read came.
            if started or self._holds(deps, found):
                return found.decisions

    def decisions_soon(self) -> tuple[Decision, ...] | None:
        """:meth:`decisions` where a short wait gives them, else the last ones worked out.

        A work-out it starts carries on, so a later call gets its answer. None means none
        is worked out yet, or what the last one was worked out from has changed.
        """
        deps = self._deps()
        until = time.monotonic() + deps.count_wait_seconds
        while True:
            work, started = self._work_in_hand(deps)
            # The thread asks ClickHouse what is ready, so that is inside the wait too.
            if not wait([work], timeout=max(0, until - time.monotonic())).done:
                break
            if work.exception() is not None:
                break
            if started:
                return work.result().decisions
        last = self._read_last
        return None if last is None else last.decisions

    def _work_in_hand(self, deps: PassDeps) -> tuple[Future[_Read], bool]:
        """The work-out that is running, else one started now, and whether it was."""
        with self._starting:
            running = self._running
            if running is not None and not running.done():
                return running, False
            work: Future[_Read] = Future()
            # A daemon, so a shutdown doesn't wait for it.
            threading.Thread(
                target=self._work_for_reads,
                args=(deps, work),
                name="feeds-read",
                daemon=True,
            ).start()
            self._running = work
        return work, True

    def _work_for_reads(self, deps: PassDeps, work: Future[_Read]) -> None:
        try:
            with self._working:
                last = self._read_last
                if last is None or not self._holds(deps, last):
                    # A count must not be given from inputs known to have changed.
                    self._read_last = None
                    snapshot = self._read(deps)
                    found = tuple(self._work_out(deps, snapshot, {}).decisions)
                    ready = tuple(
                        (name, held.ready) for name, held in snapshot.inputs.sources.items()
                    )
                    day = snapshot.inputs.today
                    last = _Read(snapshot.signature, day, ready, found)
                    self._read_last = last
        except BaseException as exc:  # unresolved, every later read would wait on it
            logger.warning("The rules were not worked out for a read", reason=_reason(exc))
            work.set_exception(exc)
        else:
            work.set_result(last)

    def _kept_decisions(self, deps: PassDeps) -> tuple[Decision, ...] | None:
        last = self._read_last
        return last.decisions if last is not None and self._holds(deps, last) else None

    def _holds(self, deps: PassDeps, last: _Read) -> bool:
        """Whether everything *last* was worked out from is as it was."""
        generation, sources, orgs = self._generation, deps.sources(), deps.orgs()
        with _stops_if_unreadable(deps.crud):
            if _signature(deps.crud, generation, sources, orgs) != last.signature:
                return False
        if deps.today().isoformat() != last.day:
            return False
        tenants = _tenants(orgs)
        return not tenants or all(
            deps.trials.ready(sources.views[name], tenants) == ready for name, ready in last.ready
        )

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
        with _stops_if_unreadable(deps.crud):
            blocked = _blocked_sources(deps.crud, sources.views)
        return {**blocked, **sources.blocked, **sources.left_out}

    def tuning_refusals(
        self, files: FeedFiles, tuning: str, rules: Iterable[tuple[str, CatalogueItem, str]]
    ) -> list[dict[str, str]]:
        """:func:`tuning_refusals` over the sources there are, or PassStoppedError."""
        deps = self._deps()
        sources = {name: SourceIn(v, frozenset()) for name, v in deps.sources().views.items()}
        inputs = Inputs(feeds=files.feeds, tunings=files.tunings, sources=sources)
        types = {name: held.for_pass() for name, held in deps.types.items()}
        return list(tuning_refusals(inputs, types, tuning, rules))

    def _run(self, deps: PassDeps, held: Held) -> PassResult:
        with _stops_if_unreadable(deps.crud):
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
            with self._pass_turn():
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

    @contextmanager
    def _pass_turn(self) -> Generator[None]:
        """Hold the work-out lock for a pass, unless the engine stops first."""
        # A read's work-out can hold it for long, and a shutdown doesn't wait for that.
        while not self._working.acquire(timeout=1):
            if self._stopping.is_set():
                raise PassStoppedError("the engine is shutting down")
        try:
            yield
        finally:
            self._working.release()

    def _work_out(
        self, deps: PassDeps, snapshot: _Snapshot, results: Mapping[ResultKey, Count]
    ) -> Change:
        answers = _Answers(self._answers, snapshot.generation)
        types = {
            name: _Remembering(name, held.for_pass(), answers) for name, held in deps.types.items()
        }
        change = work_out(snapshot.inputs, snapshot.outputs, results, types=types, cron=deps.cron)
        self._answers = answers.used
        return change

    def _read(self, deps: PassDeps) -> _Snapshot:
        crud = deps.crud
        # Named before the sources are read, so no commit rests on an older reading of one.
        with _stops_if_unreadable(crud):
            head = crud.head_revision()
        generation, sources, orgs = self._generation, deps.sources(), deps.orgs()
        tenants = _tenants(orgs)
        with _stops_if_unreadable(crud), crud.reading():
            # A source directory that can't be listed reads as no sources.
            listed(crud, SOURCES)
            signature = _signature(crud, generation, sources, orgs)
            feed_files = take_feed_files(crud)
            rule_files = _take_rules(crud)
            hunt_files = _take_hunts(crud, sources.views)
        with _stops_if_unreadable(crud):
            files = feed_files()
            if files.broken:
                raise PassStoppedError(
                    f"fix {', '.join(sorted(error.path for error in files.broken))} first"
                )
            rules, unreadable = rule_files()
            hunts, blocked = hunt_files()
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
            tunings=files.tunings,
            items=files.items,
            fetched=files.fetched,
            sources=seen,
            orgs=orgs,
            today=deps.today().isoformat(),
        )
        outputs = Outputs(rules=rules, hunts=hunts, blocked=blocked, unreadable=unreadable)
        return _Snapshot(head, generation, signature, sources, inputs, outputs)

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


def _reason(exc: BaseException) -> str:
    """What a log line says of *exc*: the pass's own reason, or the kind of failure."""
    own = isinstance(exc, PassStoppedError | TrialUnavailableError)
    return str(exc) if own else failure_reason(exc)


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
    classes = (FEEDS, GROUPS, TUNINGS, CHOICES, CATALOGUE, RULES, HUNTS)
    with crud.reading():
        trees = crud.repo.tree_ids([crud.resource_class(c).directory for c in classes])
    seen = {name: _seen(view) for name, view in sources.views.items()}
    return _hashed([trees, generation, seen, dict(sources.blocked), dict(orgs)])


def _seen(view: SourceView) -> list[Any]:
    """What of a source's view a rule's binding can depend on, besides its name."""
    columns, types = sorted(view.columns), dict(view.column_types)
    return [view.database, view.table, columns, view.definition, types]


def _hashed(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _tenants(orgs: Mapping[str, tuple[str, ...]]) -> list[str]:
    return sorted({tenant for held in orgs.values() for tenant in held})


def _rule_file(name: str, doc: dict[str, Any]) -> dict[str, Any] | None:
    """A rule file as a pass reads it, or None for one of the engine's to be written again."""
    if is_feed_rule(doc):
        if not is_rule_whole(doc):
            return None
        if "next" in doc and not is_version_whole(doc["next"]):
            return {key: value for key, value in doc.items() if key != "next"}
    return doc


def _take_rules(
    crud: GitCrud,
) -> Callable[[], tuple[dict[str, dict[str, Any]], frozenset[str]]]:
    """Copy the rule files now, and return what gives each that parses and the others' names.

    The docs are kept for the next read, so nothing may change one in place.
    """
    with crud.reading():
        taken = crud.taken(RULES, listed(crud, RULES), _rule_file)

    def parse() -> tuple[dict[str, dict[str, Any]], frozenset[str]]:
        found: dict[str, dict[str, Any]] = {}
        unreadable = set()
        for name, doc in taken().items():
            if isinstance(doc, Unreadable):
                unreadable.add(name)
            elif doc is not None:
                found[name] = doc
        return found, frozenset(unreadable)

    return parse


def _engine_hunt_names(crud: GitCrud) -> list[str]:
    """The names a hunt of the engine's can have."""
    return [name for name in listed(crud, HUNTS) if name.startswith(GENERATED_HUNT_PREFIX)]


def _generated_hunts(crud: GitCrud) -> list[str]:
    """The names of the hunts the engine wrote, less any that doesn't parse."""
    with crud.reading():
        taken = crud.taken(HUNTS, _engine_hunt_names(crud), is_generated_hunt)
    return [name for name, generated in taken().items() if generated is True]


def _hunt_file(name: str, doc: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    return doc, _hunt_problem(name, doc)


def _take_hunts(
    crud: GitCrud, sources: Mapping[str, SourceView]
) -> Callable[[], tuple[dict[str, dict[str, Any]], dict[str, str]]]:
    """The generated hunts by source, and the sources whose hunt can't be written.

    The docs are kept for the next read, so nothing may change one in place.
    """
    with crud.reading():
        taken = crud.taken(HUNTS, _engine_hunt_names(crud), _hunt_file)

    def parse() -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        hunts: dict[str, dict[str, Any]] = {}
        blocked: dict[str, str] = {}
        for name, held in taken().items():
            source = name.removeprefix(GENERATED_HUNT_PREFIX)
            if isinstance(held, Unreadable):
                why = _UNREAD_HUNT
            else:
                doc, why = held
                if why is None:
                    hunts[source] = doc
                    continue
            if source in sources:
                blocked[source] = f"hunts/{name} {why}"
        return hunts, blocked

    return parse


_UNREAD_HUNT = "can't be read, so fix it there"


def _hunt_problem(name: str, doc: dict[str, Any]) -> str | None:
    """Why the engine can't write the hunt stored as *name*, or None."""
    if not is_generated_hunt(name, doc):
        return "is a person's hunt, so make it again under another name"
    if not is_hunt_whole(doc):
        return "has an entry the engine doesn't write, so fix it there"
    return None


def _blocked_sources(crud: GitCrud, sources: Mapping[str, SourceView]) -> dict[str, str]:
    """The blocked sources of :func:`_take_hunts`."""
    with crud.reading():
        taken = crud.taken(HUNTS, _engine_hunt_names(crud), _hunt_problem)
    blocked: dict[str, str] = {}
    for name, why in taken().items():
        if isinstance(why, Unreadable):
            why = _UNREAD_HUNT
        source = name.removeprefix(GENERATED_HUNT_PREFIX)
        if why is not None and source in sources:
            blocked[source] = f"hunts/{name} {why}"
    return blocked
