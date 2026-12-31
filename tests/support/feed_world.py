#  Project:      dfe-engine
#  File:         tests/support/feed_world.py
#  Purpose:      Inputs, outputs and counts for the pass, held in memory
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The pass's inputs and outputs as dictionaries, settled the way a pass settles main.

An item's ``wants`` names its condition, and ``matches`` says what each condition matches a
day for each tenant. The condition ``boom`` can't be counted. A rule whose ``where_clause``
was edited is counted by that text.
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date
from typing import Any

from dfe_engine.feeds.change import Change, Count, Inputs, Outputs, SourceIn, work_out
from dfe_engine.feeds.models import CatalogueItem, Feed, RuleChoice, RuleGroup, RuleTuning
from dfe_engine.feeds.rule_pass import _MOST_ROUNDS
from dfe_engine.feeds.trial import Condition, DayCounts, TrialUnavailableError
from dfe_engine.feeds.types import SourceView
from dfe_engine.yaml_utils import yaml_dump_string, yaml_load_string
from tests.support.feed_types import NAME, MadeUpType, item_file, runs_as

TYPES = {NAME: MadeUpType()}
CRON = "*/15 * * * *"


def source(columns: str = "a b", ready: str = "acme beta", name: str = "wef") -> SourceIn:
    view = SourceView(name, "db", name, frozenset(columns.split()), {})
    return SourceIn(view, frozenset(ready.split()))


def item(item_id: str = "one", wants: str = "x", reads: str = "a", **kw: Any) -> CatalogueItem:
    body = {"id": item_id, "wants": wants, "reads": reads.split()}
    for key in ("reject", "sql", "missing"):
        if said := kw.pop(key, None):
            body[key] = said
    body |= {key: kw[key] for key in ("title", "level", "author", "tags") if key in kw}
    fields: dict[str, Any] = {"title": item_id, "path": "a.yaml", **kw}
    return CatalogueItem(id=item_id, body=yaml_dump_string(body), **fields)


class Counter:
    """A counter that says what it was told to, and records what it was asked."""

    def __init__(self) -> None:
        self.ready_tenants = {"acme", "beta"}
        self.matches: dict[tuple[str, str], int] = {}
        # What it counts on one day alone, and why it can't count.
        self.matches_on: dict[tuple[str, str, date], int] = {}
        self.fails: dict[tuple[str, str], str] = {}
        self.asked: list[date] = []
        self.down = False
        # What happens once while it counts, and once while it says what is ready.
        self.meanwhile: Callable[[], object] | None = None
        self.on_ready: Callable[[], object] | None = None

    def ready(self, source: SourceView, tenants: Collection[str]) -> frozenset[str]:
        if self.on_ready is not None:
            self.on_ready, act = None, self.on_ready
            act()
        return frozenset(self.ready_tenants) & set(tenants)

    def count(
        self,
        rules: Mapping[str, Condition],
        source: SourceView,
        tenants: Sequence[str],
        day: date,
        *,
        check: Callable[[], None],
    ) -> DayCounts:
        if self.down:
            raise TrialUnavailableError("the source can't be read")
        if self.meanwhile is not None:
            self.meanwhile, act = None, self.meanwhile
            act()
        self.asked.append(day)
        wanted = {version: runs_as(condition) for version, condition in rules.items()}

        def matched(wants: str, tenant: str) -> int:
            usual = self.matches.get((wants, tenant), 0)
            return self.matches_on.get((wants, tenant, day), usual)

        return DayCounts(
            {version: {t: matched(wants, t) for t in tenants} for version, wants in wanted.items()},
            {
                version: {t: why for t in tenants if (why := self.fails.get((wants, t)))}
                for version, wants in wanted.items()
            },
        )


def tuning(value: Any, rules: list[str] | str = "any", on: str = "a") -> dict[str, Any]:
    """A Sigma Filter that leaves out the events whose *on* is *value*."""
    return {
        "title": f"Not {value}",
        "logsource": {"product": "windows"},
        "filter": {"rules": rules, "selection": {on: value}, "condition": "not selection"},
    }


class World:
    """Main, as far as the pass reads and writes it."""

    def __init__(self) -> None:
        self.feeds = {"core": Feed(type=NAME, from_="git", location="https://x/r.git")}
        self.groups = {"g": RuleGroup(feed="core", match={}, orgs=["acme", "beta"])}
        self.choices: dict[tuple[str, str], RuleChoice] = {}
        self.items = {"core": {"one": item()}}
        self.fetched: dict[str, Any] = {}
        self.tunings: dict[str, RuleTuning] = {}
        self.sources = {"wef": source()}
        self.orgs = {"acme": ("acme",), "beta": ("beta",)}
        self.today = "2026-12-01"
        self.matches: dict[tuple[str, str], int] = {}
        self.rules: dict[str, dict[str, Any]] = {}
        self.hunts: dict[str, dict[str, Any]] = {}
        self.blocked: dict[str, str] = {}
        self.unreadable: set[str] = set()
        self.counted: list[str] = []

    def inputs(self) -> Inputs:
        return Inputs(
            self.feeds,
            self.groups,
            self.choices,
            self.items,
            self.fetched,
            self.sources,
            self.orgs,
            self.today,
            self.tunings,
        )

    def outputs(self) -> Outputs:
        return Outputs(self.rules, self.hunts, self.blocked, frozenset(self.unreadable))

    def set_item(self, **kw: Any) -> None:
        made = item(**kw)
        self.items["core"][made.id] = made

    def tune(self, name: str, value: str, rules: list[str] | str = "any", on: str = "a") -> None:
        self.tunings[name] = RuleTuning.model_validate(tuning(value, rules, on))

    def choose(self, item_id: str = "one", **kw: Any) -> None:
        self.choices[("core", item_id)] = RuleChoice.model_validate(kw)

    def apply(self, change: Change) -> None:
        # A round trip through YAML, as a commit and a read would make.
        for name, doc in change.rules.items():
            self.rules[name] = yaml_load_string(yaml_dump_string(doc))
        for name in change.removed_rules:
            del self.rules[name]
        for name, doc in change.hunts.items():
            self.hunts[name] = yaml_load_string(yaml_dump_string(doc))
        for name in change.removed_hunts:
            del self.hunts[name]

    def settle(self) -> Change:
        """Write and count until there is nothing left of either, and return the last look."""
        results: dict = {}
        self.counted = []
        for _ in range(_MOST_ROUNDS):
            change = work_out(self.inputs(), self.outputs(), results, types=TYPES, cron=CRON)
            if change.writes:
                self.apply(change)
                continue
            if not change.trials:
                return change
            trial = change.trials[0]
            for version, condition in trial.rules.items():
                wants = runs_as(condition)
                self.counted.append(wants)
                for tenant in trial.tenants:
                    found = Count(None, "no memory") if wants == "boom" else None
                    results[(trial.source, version, trial.days, tenant)] = found or Count(
                        self.matches.get((wants, tenant), 0)
                    )
        raise AssertionError("the change never settled")

    def entry(self, source_name: str = "wef") -> dict[str, Any]:
        """The one rule entry of a source's hunt, its org list in place."""
        hunt = self.hunts[source_name]
        [entry] = hunt["rules"]
        return {**entry, "orgs": hunt["org_lists"][entry["orgs"]]}

    def rule(self) -> dict[str, Any]:
        [doc] = self.rules.values()
        return doc

    def runs(self) -> list[str]:
        """The orgs the one rule runs for."""
        if "wef" not in self.hunts or not self.hunts["wef"]["rules"]:
            return []
        entry = self.entry()
        return sorted(set(entry["orgs"]) - set(entry.get("held", {})))


__all__ = ["World", "item", "item_file", "source"]
