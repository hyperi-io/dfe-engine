#  Project:      dfe-engine
#  File:         feeds/change.py
#  Purpose:      What the inputs on main make of the generated rules and hunts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Work out the generated rules and hunts from the inputs, the outputs and the trial counts.

Nothing here reads a clock, a file or a database. Given the same three it returns the
same change, and the trials it still needs.
"""

import hashlib
import json
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeGuard

from dfe_engine.feeds.models import (
    CatalogueItem,
    Feed,
    FetchRecord,
    RuleChoice,
    RuleGroup,
    RuleTuning,
)
from dfe_engine.feeds.trial import Condition
from dfe_engine.feeds.types import (
    Bound,
    FeedType,
    Item,
    Rejected,
    SourceView,
    Tuning,
    Waiting,
    storable,
)
from dfe_engine.gitcrud.commit_policy import NAME_MAX
from dfe_engine.hunts.customers import ORG_LISTS
from dfe_engine.hunts.rule_model import SEVERITIES
from dfe_engine.hunts.rule_names import feed_origin

_DEFAULT_SEVERITY = "medium"
_RULE_NAME_MAX = min(NAME_MAX, 128)
_UNSTORABLE = "it holds a character the deploy repo can't keep"

type ResultKey = tuple[str, str, int, str]
"""A count's source, rule version, trial days and tenant id."""


@dataclass(frozen=True, slots=True)
class Count:
    """What a trial gave for one rule and tenant: its worst day, or why there is none."""

    matches: int | None
    why: str = ""


@dataclass(frozen=True, slots=True)
class SourceIn:
    """A source as the pass sees it.

    Attributes:
        view: What a rule binds to.
        ready: The tenant ids with an event a day old.
    """

    view: SourceView
    ready: frozenset[str]


@dataclass(frozen=True, slots=True)
class Inputs:
    """What main holds that a person or the fetch wrote, with the sources and orgs."""

    feeds: Mapping[str, Feed] = field(default_factory=dict)
    groups: Mapping[str, RuleGroup] = field(default_factory=dict)
    choices: Mapping[tuple[str, str], RuleChoice] = field(default_factory=dict)
    items: Mapping[str, Mapping[str, CatalogueItem]] = field(default_factory=dict)
    fetched: Mapping[str, FetchRecord] = field(default_factory=dict)
    sources: Mapping[str, SourceIn] = field(default_factory=dict)
    orgs: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    today: str = ""
    tunings: Mapping[str, RuleTuning] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Outputs:
    """What main holds that the engine writes.

    Attributes:
        rules: Every rule file that parses, by name, a person's included.
        hunts: The generated hunts, by source.
        blocked: The sources whose hunt can't be written, and why.
        unreadable: The names of the rule files that don't parse, whoever wrote them.
    """

    rules: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    hunts: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    blocked: Mapping[str, str] = field(default_factory=dict)
    unreadable: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Trial:
    """One source's rules that need counting.

    Attributes:
        source: The source read.
        days: How many whole days back.
        rules: Each condition by its version.
        tenants: The tenant ids counted for.
    """

    source: str
    days: int
    rules: Mapping[str, Condition]
    tenants: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Decision:
    """Something that isn't running, and why.

    Attributes:
        state: noisy, unmeasured, version_waiting, waiting, rejected or name_taken.
        tuning: The rule tuning *detail* tells of, where it tells of one.
    """

    state: str
    feed: str
    item: str
    source: str = ""
    org: str = ""
    matches: int | None = None
    detail: str = ""
    tuning: str = ""

    @property
    def needs_a_person(self) -> bool:
        """Whether a person decides on it, rather than it settling by itself."""
        return self.state in {"noisy", "unmeasured", "version_waiting", "name_taken"}


@dataclass(slots=True)
class Change:
    """What to write, what to try first, and what waits on a person."""

    rules: dict[str, dict[str, Any]] = field(default_factory=dict)
    removed_rules: list[str] = field(default_factory=list)
    hunts: dict[str, dict[str, Any]] = field(default_factory=dict)
    removed_hunts: list[str] = field(default_factory=list)
    trials: list[Trial] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    turned_on: list[tuple[str, str, int | None]] = field(default_factory=list)

    @property
    def writes(self) -> bool:
        """Whether there is anything to commit."""
        return bool(self.rules or self.removed_rules or self.hunts or self.removed_hunts)


def _is_count(matches: Any) -> bool:
    return isinstance(matches, int) and not isinstance(matches, bool) and matches >= 0


def _are_counts(counts: Any) -> bool:
    return isinstance(counts, dict) and all(map(_is_count, counts.values()))


def _is_held(state: Any) -> bool:
    if not isinstance(state, dict) or ("matches" in state and not _is_count(state["matches"])):
        return False
    said = state.get("stopped") is True or isinstance(state.get("unmeasured"), str)
    return said or "matches" in state


def is_hunt_whole(doc: Mapping[str, Any]) -> bool:
    """Whether every org list, hold and count of a generated hunt can be used."""
    lists, entries = doc.get(ORG_LISTS), doc.get("rules")
    if not isinstance(lists, dict) or not isinstance(entries, list):
        return False
    if not all(
        isinstance(orgs, list) and all(isinstance(org, str) for org in orgs)
        for orgs in lists.values()
    ):
        return False
    return all(
        isinstance(entry, dict)
        and isinstance(entry.get("rule_name"), str)
        and isinstance(entry.get("orgs"), str)
        and entry["orgs"] in lists
        and isinstance(held := entry.get("held", {}), dict)
        and all(map(_is_held, held.values()))
        and _are_counts(entry.get("over", {}))
        for entry in entries
    )


def is_rule_whole(doc: Mapping[str, Any]) -> bool:
    """Whether a generated rule says what it came from, what it reads and what it tests."""
    origin = feed_origin(doc) or {}
    return (
        all(isinstance(origin.get(key), str) for key in ("feed", "item", "source"))
        and all(
            isinstance(names := origin.get(key, []), list)
            and all(isinstance(name, str) for name in names)
            for key in ("columns", "tunings", "tuning_columns")
        )
        and _is_condition(doc.get("bound_condition"))
    )


def is_version_whole(waiting: Any) -> TypeGuard[dict[str, Any]]:
    """Whether the version a generated rule keeps waiting can be let in or tried again."""
    return (
        isinstance(waiting, dict)
        and _is_condition(waiting.get("bound_condition"))
        and isinstance(waiting.get("tried"), str)
        and isinstance(waiting.get("uncounted", ""), str)
        and _are_counts(waiting.get("counts", {}))
        and _are_counts(waiting.get("was", {}))
    )


def _is_condition(block: Any) -> bool:
    if not isinstance(block, dict) or not block:
        return False
    try:
        # version_of sorts the keys, which a mapping with a number and a word can't be.
        json.dumps(block, sort_keys=True, default=str)
    except TypeError, ValueError:
        return False
    return True


def version_of(block: Mapping[str, Any]) -> str:
    """What names a condition: every test with what it reads, and nothing else of the rule."""
    # The digest covers the SQL a person reads too, whose wording changes no test.
    return _hashed({key: value for key, value in block.items() if key != "digest"})


def _hashed(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _condition(doc: Mapping[str, Any]) -> Condition:
    """What a rule file tests."""
    return Condition(doc["bound_condition"], str(doc.get("where_clause") or ""))


def rule_name(source: str, feed: str, item: str) -> str:
    """The name of the rule *item* of *feed* makes on *source*."""
    tail = hashlib.sha256(f"{feed}/{item}".encode()).hexdigest()[:6]
    stem = f"{source}_{item.replace('.', '-')}"
    return f"{stem[: _RULE_NAME_MAX - len(tail) - 1]}_{tail}"


@dataclass(slots=True)
class _Org:
    """One org a rule was tried for: why it doesn't run it, or its count over the feed's."""

    held: dict[str, Any] | None = None
    over: int | None = None
    # The count this pass judged it on, which only the commit message says.
    counted: int | None = None


@dataclass(frozen=True, slots=True)
class _Judged:
    """What the results say of one version for one org."""

    state: str
    matches: int | None = None
    why: str = ""


class _Trials:
    """The counts there are, and the ones asked for."""

    def __init__(self, results: Mapping[ResultKey, Count]) -> None:
        self._results = results
        self._wanted: dict[tuple[str, int], tuple[dict[str, Condition], set[str]]] = {}

    def judge(
        self,
        source: SourceIn,
        condition: Condition,
        tenants: tuple[str, ...],
        days: int,
        *,
        first: bool,
    ) -> _Judged:
        """The count of *condition* for an org, asking for a trial where one is missing.

        An org tried for the *first* time waits for events a day old.
        """
        if days == 0:
            return _Judged("counted", 0)
        if first and not source.ready.intersection(tenants):
            return _Judged("not_ready")
        # An edit of either half decides which of the two the runner runs.
        version = _hashed([condition.block, condition.where_clause])
        found = [self._results.get((source.view.name, version, days, t)) for t in tenants]
        if any(count is None for count in found):
            rules, asked = self._wanted.setdefault((source.view.name, days), ({}, set()))
            rules[version] = condition
            asked.update(tenants)
            return _Judged("missing")
        counts = [count for count in found if count is not None]
        matches = [count.matches for count in counts if count.matches is not None]
        if len(matches) < len(counts):
            why = next(count.why for count in counts if count.matches is None)
            return _Judged("failed", why=why)
        return _Judged("counted", max(matches, default=0))

    def wanted(self) -> list[Trial]:
        return [
            Trial(source, days, rules, tuple(sorted(tenants)))
            for (source, days), (rules, tenants) in sorted(self._wanted.items())
        ]


@dataclass(frozen=True, slots=True)
class Limits:
    """What one rule of one source may match a day, per org."""

    choice: RuleChoice | None
    source: str
    usual: int
    trials: bool = True
    """False where the feed turns every rule on untried."""

    def of(self, org: str) -> int:
        """The most matches a day that *org* lets the rule have."""
        held = self.choice.for_org(self.source, org) if self.choice else None
        return held.limit if held and held.limit is not None else self.usual

    def stopped(self, org: str) -> bool:
        """Whether *org* chose to stop the rule."""
        held = self.choice.for_org(self.source, org) if self.choice else None
        return held is not None and held.stop

    def running(self, matches: int, org: str) -> _Org:
        """An org that runs a rule matching *matches* a day."""
        over = matches if self.usual < matches <= self.of(org) else None
        return _Org(over=over, counted=matches)

    def from_count(self, matches: int, org: str) -> _Org:
        """An org held or run on its count."""
        if self.trials and matches > self.of(org):
            return _Org(held={"matches": matches})
        return self.running(matches, org)


def _by_rule(hunt: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Each rule's entry of a hunt, the first where one rule has two."""
    found: dict[str, Mapping[str, Any]] = {}
    for entry in hunt.get("rules") or []:
        found.setdefault(entry.get("rule_name"), entry)
    return found


def _apply_limits(
    tried: dict[str, _Org], asked: Mapping[str, tuple[str, ...]], limits: Limits, today: str
) -> None:
    """Drop the orgs no longer asked for, and set each other by its count and the choices."""
    for org in [org for org in tried if org not in asked]:
        del tried[org]
    for org in asked:
        state = tried.get(org)
        if limits.stopped(org):
            held: dict[str, Any] = {"stopped": True}
            if state is not None:
                count = state.over
                if count is None and state.held:
                    count = state.held.get("matches")
                if count is not None:
                    held["matches"] = count
            tried[org] = _Org(held=held)
            continue
        if state is None:
            continue
        if not limits.trials and state.held and "unmeasured" in state.held:
            tried[org] = _Org()
        elif state.held is None:
            if state.over is not None:
                tried[org] = limits.from_count(state.over, org)
        elif "matches" in state.held:
            tried[org] = limits.from_count(state.held["matches"], org)
        elif state.held.get("stopped") or state.held.get("tried") != today:
            # A stop taken back, or a count that failed on an earlier day, is tried again.
            del tried[org]


def _over(counts: Mapping[str, int], was: Mapping[str, int], limits: Limits) -> dict[str, int]:
    """The orgs a version is too noisy for, each with its own count."""
    return {
        org: n
        for org, n in counts.items()
        if n > limits.of(org) and not (org in was and n <= was[org])
    }


def version_waits_for(
    waiting: Mapping[str, Any], running: Collection[str], limits: Limits
) -> dict[str, int | None]:
    """The orgs of *running* that a waiting version needs a person for, each with its count.

    A version that couldn't be counted waits for all of them, with no count.
    """
    if waiting.get("uncounted"):
        return dict.fromkeys(running)
    over = _over(waiting.get("counts", {}), waiting.get("was", {}), limits)
    return {org: matches for org, matches in over.items() if org in running}


def is_wanted(item: CatalogueItem, choice: RuleChoice | None) -> bool:
    """Whether a group that asks for *item* can run it.

    One that upstream retired is asked for only as a person's edit of it.
    """
    if choice is None:
        return not item.dropped
    return not choice.off and (not item.dropped or choice.edit is not None)


def named_tunings(tunings: Mapping[str, RuleTuning]) -> tuple[Tuning, ...]:
    """The tunings as a feed type takes them, in the order a condition joins them."""
    return tuple(held.named(name) for name, held in sorted(tunings.items()))


def text_of(item: CatalogueItem, choice: RuleChoice | None) -> str:
    """The text *item* runs as: a person's edit, else upstream's."""
    return item.body if choice is None or choice.edit is None else choice.edit


def touching(
    feed_type: FeedType, tunings: Sequence[Tuning], item: CatalogueItem, text: str
) -> tuple[Tuning, ...]:
    """The tunings that apply to *item* where it runs as *text*."""
    if not tunings:
        return ()
    # An edit may change the log source and the title, and a tuning may name either title.
    labels, titles = item.labels, [item.title]
    if text != item.body:
        said = feed_type.describe(text)
        labels, titles = said.labels, [item.title, said.title]
    held = [Item(id=item.id, body=text, title=title, labels=labels) for title in titles]
    return tuple(t for t in tunings if any(feed_type.touches(t, one) for one in held))


def tuning_refusals(
    inputs: Inputs,
    types: Mapping[str, FeedType],
    tuning: str,
    rules: Iterable[tuple[str, CatalogueItem, str]],
) -> Iterator[dict[str, str]]:
    """Why each rule, a feed's item with its text, leaves the tuning named *tuning* out, by source."""
    work = _Work(inputs, Outputs(), {}, types)
    for feed, item, text in rules:
        fits = {name: work.fit(feed, item, text, at) for name, at in inputs.sources.items()}
        yield {
            name: fit.left_out[tuning]
            for name, fit in fits.items()
            if isinstance(fit, _Fit) and tuning in fit.left_out
        }


def _kept(tried: Mapping[str, _Org]) -> dict[str, _Org]:
    """The orgs that run a rule or stopped it, without the counts that held any."""
    return {
        org: _Org(held={"stopped": True}) if state.held else state
        for org, state in tried.items()
        if not state.held or state.held.get("stopped")
    }


@dataclass(frozen=True, slots=True)
class _Fit:
    """A text bound to a source with each tuning that binds there.

    Attributes:
        text: What was bound.
        binding: Its condition, with the applied tunings in it.
        applied: The names of those tunings.
        left_out: Why each other tuning isn't in it.
        tuning_columns: The columns only the tunings read.
    """

    text: str
    binding: Bound
    applied: tuple[str, ...]
    left_out: Mapping[str, str]
    tuning_columns: frozenset[str]


@dataclass(slots=True)
class _Rule:
    """A rule as it will be: the file, the orgs it was tried for and what each accepts."""

    doc: dict[str, Any]
    tried: dict[str, _Org]
    limits: Limits


class _Work:
    def __init__(
        self,
        inputs: Inputs,
        outputs: Outputs,
        results: Mapping[ResultKey, Count],
        types: Mapping[str, FeedType],
    ) -> None:
        self.inputs = inputs
        self.outputs = outputs
        self.types = types
        self.tunings = named_tunings(inputs.tunings)
        self.trials = _Trials(results)
        self.change = Change()
        # A scan of a hunt for each of its rules is quadratic.
        self._entries = {source: _by_rule(hunt) for source, hunt in outputs.hunts.items()}

    def tried(self, source: str, name: str) -> dict[str, _Org]:
        """The orgs the hunt of *source* says *name* was tried for."""
        entry = self._entries.get(source, {}).get(name)
        if entry is None:
            return {}
        lists = self.outputs.hunts[source].get(ORG_LISTS) or {}
        held = entry.get("held") or {}
        over = entry.get("over") or {}
        return {
            org: _Org(dict(held[org]) if org in held else None, over.get(org))
            for org in lists.get(entry.get("orgs"), [])
        }

    def decide(self, state: str, feed: str, item: str, **about: Any) -> None:
        self.change.decisions.append(Decision(state, feed, item, **about))

    def asked(self, feed: str, item: CatalogueItem | None) -> dict[str, tuple[str, ...]]:
        """The registered orgs a group asks *item* for, with their tenant ids."""
        if item is None or not is_wanted(item, self.inputs.choices.get((feed, item.id))):
            return {}
        return {
            org: self.inputs.orgs[org]
            for group in self.inputs.groups.values()
            if group.feed == feed and group.asks_for(item.id, item.labels)
            for org in group.orgs
            if org in self.inputs.orgs
        }

    def is_edited(self, feed: str, doc: Mapping[str, Any]) -> bool:
        """Whether a person changed what the rule *doc* of *feed* tests."""
        condition = _condition(doc)
        feed_type = self.types[self.inputs.feeds[feed].type]
        return feed_type.is_edited(condition.block, condition.where_clause)

    def moved(self, feed: str) -> bool:
        """Whether *feed* points somewhere its catalogue didn't come from."""
        record = self.inputs.fetched.get(feed)
        return record is not None and record.origin != self.inputs.feeds[feed].origin

    def keys(self) -> list[tuple[str, str, str]]:
        """Every (source, feed, item) a group asks for or a generated rule is there for."""
        found = {
            (source, feed, item.id)
            for feed, items in self.inputs.items.items()
            if feed in self.inputs.feeds
            for item in items.values()
            if self.asked(feed, item)
            for source in self.inputs.sources
        }
        for doc in self.outputs.rules.values():
            if origin := feed_origin(doc):
                found.add((origin["source"], origin["feed"], origin["item"]))
        return sorted(found)

    def bind(
        self, feed: str, text: str, tunings: Sequence[Tuning], source: SourceIn
    ) -> Bound | Waiting | Rejected:
        feed_type = self.types.get(self.inputs.feeds[feed].type)
        if feed_type is None:
            return Waiting(f"this engine reads no feed type {self.inputs.feeds[feed].type!r}")
        try:
            found = feed_type.bind(text, tunings, source.view)
        except Exception as exc:  # one item's text never stops the others
            return Rejected(f"the feed type can't read it: {type(exc).__name__}")
        if isinstance(found, Bound):
            held = [found.block, found.where_clause, found.missing, sorted(found.columns)]
            if not storable(held):
                return Rejected(_UNSTORABLE)
        return found

    def fit(
        self, feed: str, item: CatalogueItem, text: str, source: SourceIn
    ) -> _Fit | Waiting | Rejected:
        """*text* bound to *source* with each of its tunings that binds there."""
        alone = self.bind(feed, text, (), source)
        if not isinstance(alone, Bound):
            return alone
        try:
            feed_type = self.types[self.inputs.feeds[feed].type]
            tunings = touching(feed_type, self.tunings, item, text)
            said = feed_type.describe(text)
        except Exception as exc:  # one item's text never stops the others
            return Rejected(f"the feed type can't read it: {type(exc).__name__}")
        about = [item.id, item.title, item.link, said.title, said.author, said.tags]
        if not storable([text, *about]):
            return Rejected(_UNSTORABLE)
        binding, applied, left_out = alone, tunings, {}
        whole = self.bind(feed, text, tunings, source) if tunings else alone
        if isinstance(whole, Bound):
            binding = whole
        else:
            applied = ()
            for tuning in tunings:
                tuned = self.bind(feed, text, (*applied, tuning), source)
                if isinstance(tuned, Bound):
                    binding, applied = tuned, (*applied, tuning)
                else:
                    left_out[tuning.name] = tuned.reason
        names = tuple(tuning.name for tuning in applied)
        return _Fit(text, binding, names, left_out, binding.columns - alone.columns)

    def limits(self, source: str, feed: str, item: CatalogueItem) -> Limits:
        """What *item* may match on *source*."""
        trial = self.inputs.feeds[feed].trial
        choice = self.inputs.choices.get((feed, item.id))
        return Limits(choice, source, trial.max_a_day, trials=trial.days > 0)

    def standing(
        self, name: str, source: str, feed: str, item: CatalogueItem, doc: dict[str, Any]
    ) -> _Rule:
        """The rule as it runs, with nothing new tried, for the orgs that still want it."""
        limits = self.limits(source, feed, item)
        tried = self.tried(source, name)
        _apply_limits(tried, self.asked(feed, item), limits, self.inputs.today)
        return _Rule(doc, tried, limits)

    def rule(
        self, name: str, source: SourceIn, feed: str, item: CatalogueItem
    ) -> tuple[_Rule | None, Bound | Waiting | Rejected]:
        """The rule *item* makes on *source* from here on, or None where it makes none."""
        existing = self.outputs.rules.get(name)
        asked = self.asked(feed, item)
        text = text_of(item, self.inputs.choices.get((feed, item.id)))
        fit = self.fit(feed, item, text, source)
        binding = fit.binding if isinstance(fit, _Fit) else fit
        trial = self.inputs.feeds[feed].trial
        limits = self.limits(source.view.name, feed, item)
        if isinstance(fit, _Fit):
            does = "waits for" if existing is None else "goes on without"
            for tuning, why in fit.left_out.items():
                detail = f"the rule {does} the rule tuning {tuning!r}: {why}"
                about = {"source": source.view.name, "detail": detail, "tuning": tuning}
                self.decide("waiting", feed, item.id, **about)

        origin = (feed_origin(existing) if existing else None) or {}
        lost = set(origin.get("columns", [])) - source.view.columns
        untuned = None
        if lost and lost <= set(origin.get("tuning_columns", [])):
            untuned = self.fit(feed, item, str(origin.get("text")), source)
        gone = bool(lost) and not isinstance(untuned, _Fit)
        if existing is None or gone:
            if not isinstance(fit, _Fit) or (existing is None and fit.left_out):
                return None, binding
            doc = self.document(name, source, feed, item, fit)
            tried: dict[str, _Org] = {}
        else:
            doc = dict(existing)
            tried = self.tried(source.view.name, name)
        _apply_limits(tried, asked, limits, self.inputs.today)

        if existing is not None and not gone:
            if isinstance(untuned, _Fit):
                # Its condition reads a column that isn't there, so no trial comes first.
                doc, tried = self.document(name, source, feed, item, untuned), _kept(tried)
            elif not isinstance(binding, Bound) or version_of(binding.block) != version_of(
                doc["bound_condition"]
            ):
                doc, tried = self.narrowed(name, source, feed, item, doc, tried)
            if not isinstance(fit, _Fit):
                doc.pop("next", None)
                self.decide("waiting", feed, item.id, source=source.view.name, detail=fit.reason)
            elif version_of(fit.binding.block) == version_of(doc["bound_condition"]):
                if self.is_edited(feed, doc):
                    doc.pop("next", None)
                else:
                    doc = self.document(name, source, feed, item, fit)
            else:
                doc, tried = self.newer(name, source, feed, item, fit, doc, tried, limits)

        for org, tenants in asked.items():
            if org in tried:
                continue
            judged = self.trials.judge(source, _condition(doc), tenants, trial.days, first=True)
            if judged.state == "counted" and judged.matches is not None:
                tried[org] = limits.from_count(judged.matches, org)
            elif judged.state == "failed":
                tried[org] = _Org(held={"unmeasured": judged.why, "tried": self.inputs.today})
            elif judged.state == "not_ready":
                detail = "the source holds no events of the org a day old, or isn't open yet"
                self.decide(
                    "waiting", feed, item.id, source=source.view.name, org=org, detail=detail
                )
        if existing is None and not tried:
            return None, binding
        return _Rule(doc, tried, limits), binding

    def narrowed(
        self,
        name: str,
        source: SourceIn,
        feed: str,
        item: CatalogueItem,
        doc: dict[str, Any],
        tried: dict[str, _Org],
    ) -> tuple[dict[str, Any], dict[str, _Org]]:
        """The running version with the tunings added since, which only take matches away.

        An org held on it is untried again. One where a tuning it had was changed or
        removed, or that a person edited, is returned as it is.
        """
        origin = feed_origin(doc) or {}
        text, had = origin.get("text"), set(origin.get("tunings", []))
        if not isinstance(text, str):
            return doc, tried
        fit = self.fit(feed, item, text, source)
        if not isinstance(fit, _Fit) or not had < set(fit.applied):
            return doc, tried
        before = self.bind(feed, text, [t for t in self.tunings if t.name in had], source)
        if not isinstance(before, Bound) or _hashed([before.block, before.where_clause]) != _hashed(
            [doc["bound_condition"], doc.get("where_clause")]
        ):
            return doc, tried
        return self.document(name, source, feed, item, fit), _kept(tried)

    def newer(
        self,
        name: str,
        source: SourceIn,
        feed: str,
        item: CatalogueItem,
        fit: _Fit,
        doc: dict[str, Any],
        tried: dict[str, _Org],
        limits: Limits,
    ) -> tuple[dict[str, Any], dict[str, _Org]]:
        """Let another version in where no org gets noisier than it accepts, else keep it waiting."""
        binding = fit.binding
        version = version_of(binding.block)
        waiting = doc.get("next")
        if waiting is not None and version_of(waiting["bound_condition"]) != version:
            waiting = None
            doc.pop("next")
        running = sorted(org for org, state in tried.items() if state.held is None)

        def replaced(counts: Mapping[str, int]) -> tuple[dict[str, Any], dict[str, _Org]]:
            # A held org is untried on the new version, and a person's stop stays with no count.
            kept = {
                org: _Org(held={"stopped": True})
                for org, state in tried.items()
                if state.held and state.held.get("stopped")
            }
            kept |= {org: limits.running(counts.get(org, 0), org) for org in running}
            return self.document(name, source, feed, item, fit), kept

        if not running:
            return replaced({})
        if waiting is not None and limits.trials:
            if "uncounted" in waiting and waiting["tried"] == self.inputs.today:
                return doc, tried
            counts = waiting.get("counts", {})
            if all(org in counts for org in running):
                asked = {org: counts[org] for org in running}
                if not _over(asked, waiting.get("was", {}), limits):
                    return replaced(asked)
                return doc, tried

        days = self.inputs.feeds[feed].trial.days
        newer, older = Condition(binding.block, binding.where_clause), _condition(doc)
        counts, was, failed, missing = {}, {}, "", False
        for org in running:
            tenants = self.inputs.orgs[org]
            new = self.trials.judge(source, newer, tenants, days, first=False)
            old = self.trials.judge(source, older, tenants, days, first=False)
            if "missing" in (new.state, old.state):
                missing = True
                continue
            if new.matches is None:
                failed = new.why
                continue
            counts[org] = new.matches
            if old.matches is not None:
                was[org] = old.matches
        if missing:
            return doc, tried
        if not failed and not _over(counts, was, limits):
            return replaced(counts)
        doc["next"] = {
            "bound_condition": dict(binding.block),
            "where_clause": binding.where_clause,
            "tried": self.inputs.today,
            **({"uncounted": failed} if failed else {"counts": counts, "was": was}),
        }
        return doc, tried

    def document(
        self, name: str, source: SourceIn, feed: str, item: CatalogueItem, fit: _Fit
    ) -> dict[str, Any]:
        """The rule file of *item* as *fit* reads it."""
        text, binding = fit.text, fit.binding
        tuned = {"tunings": list(fit.applied), "tuning_columns": sorted(fit.tuning_columns)}
        # A catalogue file committed by hand may disagree with its own body.
        said = self.types[self.inputs.feeds[feed].type].describe(text)
        created = self.outputs.rules.get(name, {}).get("created_at")
        if not isinstance(created, str):
            created = f"{self.inputs.today}T00:00:00+00:00"
        return {
            "rule_id": name,
            "name": said.title or item.title or item.id,
            "severity": said.level if said.level in SEVERITIES else _DEFAULT_SEVERITY,
            "source": source.view.name,
            "source_db": source.view.database,
            "source_table": source.view.table,
            "where_clause": binding.where_clause,
            "bound_condition": dict(binding.block),
            "origin": {
                "feed": feed,
                "item": item.id,
                "source": source.view.name,
                "text": text,
                "link": item.link,
                "author": said.author,
                "tags": list(said.tags),
                "columns": sorted(binding.columns),
                "missing": list(binding.missing),
                **(tuned if fit.applied else {}),
            },
            "created_at": created,
        }


def _list_name(at: int) -> str:
    letter = "abcdefghijklmnopqrstuvwxyz"[at % 26]
    return letter if at < 26 else f"{letter}{at // 26}"


def _hunt(
    source: SourceIn,
    existing: Mapping[str, Any] | None,
    rules: Mapping[str, Mapping[str, _Org]],
    orgs: Mapping[str, tuple[str, ...]],
    cron: str,
) -> dict[str, Any]:
    """The generated hunt of *source*, keeping what a person set in the one there is."""
    lists = sorted({tuple(sorted(tried)) for tried in rules.values()})
    named = {members: _list_name(at) for at, members in enumerate(lists)}
    entries = []
    for name, tried in sorted(rules.items()):
        entry: dict[str, Any] = {"rule_name": name, "orgs": named[tuple(sorted(tried))]}
        if held := {org: state.held for org, state in sorted(tried.items()) if state.held}:
            entry["held"] = held
        if over := {org: s.over for org, s in sorted(tried.items()) if s.over is not None}:
            entry["over"] = over
        entries.append(entry)
    customers = sorted({org for members in lists for org in members})
    kept = dict(existing or {})
    return {
        "display_name": f"Feeds {source.view.name}",
        "cron": cron,
        "log_buffer": 60,
        **kept,
        "global_source_table_name": f"{source.view.database}.{source.view.table}",
        "customers": customers,
        "customer_tenant_ids": {org: list(orgs[org]) for org in customers},
        ORG_LISTS: {name: list(members) for members, name in named.items()},
        "rules": entries,
    }


def hunt_names_org(hunt: Mapping[str, Any], org: str) -> bool:
    """Whether a generated hunt runs a rule for *org* or carries its tenant ids."""
    lists = (hunt.get(ORG_LISTS) or {}).values()
    named = [*lists, hunt.get("customers") or (), hunt.get("customer_tenant_ids") or ()]
    return any(org in orgs for orgs in named)


def hunt_without_org(hunt: Mapping[str, Any], org: str) -> dict[str, Any] | None:
    """A generated hunt with *org* taken off, or None where no rule of it is left to run."""
    lists = {
        name: [held for held in members if held != org]
        for name, members in (hunt.get(ORG_LISTS) or {}).items()
    }
    entries = []
    for entry in hunt.get("rules") or []:
        if not lists.get(entry.get("orgs")):
            continue
        kept = dict(entry)
        for key in ("held", "over"):
            if org not in (kept.get(key) or {}):
                continue
            if rest := {name: value for name, value in kept[key].items() if name != org}:
                kept[key] = rest
            else:
                del kept[key]
        entries.append(kept)
    if not entries:
        return None
    used = {entry["orgs"] for entry in entries}
    left = dict(hunt)
    left["rules"] = entries
    left[ORG_LISTS] = {name: members for name, members in lists.items() if name in used}
    for key in ("customers", "customer_tenant_ids"):
        if isinstance(held := left.get(key), dict):
            left[key] = {name: ids for name, ids in held.items() if name != org}
        elif isinstance(held, list):
            left[key] = [name for name in held if name != org]
    return left


def work_out(
    inputs: Inputs,
    outputs: Outputs,
    results: Mapping[ResultKey, Count],
    *,
    types: Mapping[str, FeedType],
    cron: str,
) -> Change:
    """What the inputs make of the outputs, as far as the counts there are allow.

    Args:
        inputs: What a person or a fetch put on main, with the sources and orgs.
        outputs: The generated rules and hunts on main.
        results: The trial counts taken so far.
        types: The feed types, which bind an item to a source.
        cron: The schedule a new hunt starts with.
    """
    work = _Work(inputs, outputs, results, types)
    change = work.change
    by_source: dict[str, dict[str, dict[str, _Org]]] = {}
    unbound: dict[tuple[str, str], list[Waiting | Rejected | Bound]] = {}
    keys = work.keys()

    for source_name, feed, item_id in keys:
        name = rule_name(source_name, feed, item_id)
        source = inputs.sources.get(source_name)
        existing = outputs.rules.get(name)
        if source_name in outputs.blocked:
            continue
        item = inputs.items.get(feed, {}).get(item_id)
        if existing is not None and feed_origin(existing) is None:
            work.decide("name_taken", feed, item_id, source=source_name, detail=f"rules/{name}")
            continue
        if name in outputs.unreadable and item is not None:
            detail = f"rules/{name} can't be read"
            work.decide("name_taken", feed, item_id, source=source_name, detail=detail)
            # The file may be the engine's, so its orgs and what they accept are kept with it.
            if tried := work.standing(name, source_name, feed, item, {}).tried:
                by_source.setdefault(source_name, {})[name] = tried
            continue
        if source is None or feed not in inputs.feeds:
            if existing is not None:
                change.removed_rules.append(name)
            continue
        if not work.asked(feed, item) or item is None:
            if existing is not None:
                change.removed_rules.append(name)
            continue
        if work.moved(feed):
            if existing is None:
                continue
            rule = work.standing(name, source_name, feed, item, existing)
        else:
            rule, binding = work.rule(name, source, feed, item)
            unbound.setdefault((feed, item_id), []).append(binding)
            if rule is None:
                if existing is not None:
                    change.removed_rules.append(name)
                continue
            if rule.doc != existing:
                change.rules[name] = rule.doc
        if rule.tried:
            by_source.setdefault(source_name, {})[name] = rule.tried
        _report(work, name, source_name, feed, item_id, rule)

    for (feed, item_id), bindings in sorted(unbound.items()):
        if any(isinstance(binding, Bound) for binding in bindings):
            continue
        rejected = [b.reason for b in bindings if isinstance(b, Rejected)]
        reasons = rejected or [b.reason for b in bindings if isinstance(b, Waiting)]
        # Many sources say the same of a rule none of them takes.
        detail = "; ".join(dict.fromkeys(reasons))
        work.decide("rejected" if rejected else "waiting", feed, item_id, detail=detail)

    # A blocked source may be the one that takes an item, and its rules still run.
    if not inputs.sources and not outputs.blocked:
        for feed, items in sorted(inputs.items.items()):
            if feed not in inputs.feeds or work.moved(feed):
                continue
            for item_id, item in sorted(items.items()):
                if work.asked(feed, item):
                    work.decide("waiting", feed, item_id, detail="no source can take it")

    for source_name, source in sorted(inputs.sources.items()):
        if source_name in outputs.blocked:
            continue
        existing_hunt = outputs.hunts.get(source_name)
        rules = by_source.get(source_name, {})
        if existing_hunt is None and not rules:
            continue
        hunt = _hunt(source, existing_hunt, rules, inputs.orgs, cron)
        if hunt != existing_hunt:
            change.hunts[source_name] = hunt
    change.removed_hunts = sorted(
        source
        for source in outputs.hunts
        if source not in inputs.sources and source not in outputs.blocked
    )
    change.removed_rules.sort()
    change.trials = work.trials.wanted()
    return change


def _report(work: _Work, name: str, source: str, feed: str, item: str, rule: _Rule) -> None:
    """Say what of *rule* waits on a person, and which orgs it turned on."""
    before = work.tried(source, name)
    for org, state in sorted(rule.tried.items()):
        held = state.held
        if held is None:
            was = before.get(org)
            if was is None or was.held is not None:
                work.change.turned_on.append((name, org, state.counted))
        elif "unmeasured" in held:
            work.decide("unmeasured", feed, item, source=source, org=org, detail=held["unmeasured"])
        elif not held.get("stopped"):
            work.decide("noisy", feed, item, source=source, org=org, matches=held["matches"])
    waiting = rule.doc.get("next") or {}
    running = [org for org, state in rule.tried.items() if state.held is None]
    about = {"source": source, "detail": waiting.get("uncounted", "")}
    for org, matches in sorted(version_waits_for(waiting, running, rule.limits).items()):
        work.decide("version_waiting", feed, item, org=org, matches=matches, **about)
