#  Project:      dfe-engine
#  File:         feeds/states.py
#  Purpose:      Where each generated rule runs, as the hunts on main say it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Read from the generated hunts as stored, so nothing is bound or counted."""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from dfe_engine.derived_files import Unreadable
from dfe_engine.feeds.change import Decision, is_hunt_whole, rule_name
from dfe_engine.feeds.models import RuleGroup
from dfe_engine.feeds.store import HUNTS, FeedFiles, listed
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.hunts.customers import ORG_LISTS, hunt_tenant_ids
from dfe_engine.hunts.rule_names import GENERATED_HUNT_PREFIX, is_generated_hunt

RUNNING = "running"
PAUSED = "paused"
NOISY = "noisy"
UNMEASURED = "unmeasured"
STOPPED = "stopped"

type HuntEntries = Mapping[str, Mapping[str, Mapping[str, Any]]]


@dataclass(frozen=True, slots=True)
class OrgRun:
    """What one org does with a rule on one source.

    Attributes:
        source: The source.
        org: The org.
        state: running, paused, noisy, unmeasured or stopped.
        matches: The most it matched in a day, where that is over the feed's limit.
        limit: The most matches a day the org accepts from it.
        detail: Why it is paused, or couldn't be measured.
    """

    source: str
    org: str
    state: str
    matches: int | None
    limit: int
    detail: str = ""


@dataclass(frozen=True, slots=True)
class GroupCounts:
    """How many of a group's items run.

    Attributes:
        items: The items it asks for.
        running: Those that run for one of its orgs or more.
        held: Those tried, that none of its orgs runs.
        idle: The rest: turned off, not tried yet or taken by no source.
        to_decide: Those of any other count that a person has to decide on for an org, or
            None while that isn't known.
    """

    items: int
    running: int
    held: int
    idle: int
    to_decide: int | None


def _why_paused(hunt: dict[str, Any]) -> str:
    """Why the hunt runner fires none of *hunt*, or an empty text."""
    if hunt.get("enabled", True) is not True:
        return "the source's hunt is turned off"
    _, unresolved = hunt_tenant_ids(hunt)
    return "an org the source's hunt names has no tenant ids" if unresolved else ""


def _frozen(value: Any) -> Any:
    """*value* with its mappings and lists made read-only."""
    if isinstance(value, dict):
        return MappingProxyType({key: _frozen(held) for key, held in value.items()})
    if isinstance(value, list):
        return tuple(map(_frozen, value))
    return value


def _entries(name: str, hunt: dict) -> Mapping[str, Mapping[str, Any]] | None:
    if not (is_generated_hunt(name, hunt) and is_hunt_whole(hunt)):
        return None
    paused = _why_paused(hunt)
    found = {}
    for entry in hunt["rules"]:
        orgs = frozenset(hunt[ORG_LISTS][entry["orgs"]])
        found[entry["rule_name"]] = _frozen(entry | {"orgs": orgs, "paused": paused})
    return MappingProxyType(found)


def take_hunt_entries(crud: GitCrud) -> Callable[[], HuntEntries]:
    """Copy the generated hunts now, and return what parses them.

    It gives each source's hunted rules by name, each with its ``orgs`` and why it's
    ``paused``. A hunt that can't be read is left out.
    """
    with crud.reading():
        names = [n for n in listed(crud, HUNTS) if n.startswith(GENERATED_HUNT_PREFIX)]
        hunts = crud.taken(HUNTS, names, _entries)
    return lambda: {
        name.removeprefix(GENERATED_HUNT_PREFIX): rules
        for name, rules in hunts().items()
        if rules is not None and not isinstance(rules, Unreadable)
    }


def limit_of(files: FeedFiles, feed: str, item: str, source: str, org: str) -> int:
    """Return the most matches a day *org* accepts from an item on *source*."""
    choice = files.choices.get((feed, item))
    held = choice.sources.get(source, {}).get(org) if choice is not None else None
    if held is not None and held.limit is not None:
        return held.limit
    return files.feeds[feed].trial.max_a_day if feed in files.feeds else 0


def item_runs(
    files: FeedFiles,
    entries: HuntEntries,
    feed: str,
    item: str,
    orgs: Collection[str] | None = None,
) -> list[OrgRun]:
    """Return what each org does with one item, by source, for *orgs* alone where given."""
    found = []
    for source, rules in sorted(entries.items()):
        entry = rules.get(rule_name(source, feed, item))
        if entry is None:
            continue
        held, over = entry.get("held") or {}, entry.get("over") or {}
        for org in sorted(entry["orgs"]):
            if orgs is not None and org not in orgs:
                continue
            limit = limit_of(files, feed, item, source, org)
            if (why := held.get(org)) is None:
                paused = entry["paused"]
                state = PAUSED if paused else RUNNING
                found.append(OrgRun(source, org, state, over.get(org), limit, paused))
                continue
            detail = str(why.get("unmeasured", ""))
            state = UNMEASURED if "unmeasured" in why else NOISY
            if why.get("stopped"):
                state = STOPPED
            found.append(OrgRun(source, org, state, why.get("matches"), limit, detail))
    return found


def group_counts(
    files: FeedFiles,
    entries: HuntEntries,
    decisions: Collection[Decision] | None,
    group: RuleGroup,
    orgs: Collection[str],
) -> GroupCounts:
    """Return how many of the items *group* asks for run for *orgs*.

    Args:
        files: The feeds and their items.
        entries: The rules each source's hunt names.
        decisions: What waits, or None while that isn't known.
        group: The group.
        orgs: Those of its orgs to count for.
    """
    asked = [
        item
        for item in files.items.get(group.feed, {}).values()
        if group.asks_for(item.id, item.labels)
    ]
    running = held = 0
    for item in asked:
        states = {run.state for run in item_runs(files, entries, group.feed, item.id, orgs)}
        if RUNNING in states:
            running += 1
        elif states:
            held += 1
    to_decide = None
    if decisions is not None:
        waiting = {
            decision.item
            for decision in decisions
            if decision.feed == group.feed
            and decision.needs_a_person
            and (decision.org in orgs if decision.org else orgs)
        }
        to_decide = sum(item.id in waiting for item in asked)
    idle = len(asked) - running - held
    return GroupCounts(len(asked), running, held, idle, to_decide)
