#  Project:      dfe-engine
#  File:         feeds/store.py
#  Purpose:      Read the feed, group, tuning, choice and catalogue files of the deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where the files of rule feeds are, and reading them from one revision."""

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache

from pydantic import BaseModel
from scalo.logger import logger

from dfe_engine.derived_files import Unreadable
from dfe_engine.feeds.models import (
    FETCH_RECORD,
    CatalogueItem,
    Feed,
    FetchRecord,
    RuleChoice,
    RuleGroup,
    RuleTuning,
)
from dfe_engine.gitcrud.engine import GitCrud, UnreadableResourceError, load_fault, printable_name
from dfe_engine.hunts.customers import orgs_of
from dfe_engine.hunts.rule_names import (
    GENERATED_HUNT_PREFIX,
    feed_origin,
    is_generated_hunt,
    rule_entries,
)
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

FEEDS = "feeds"
GROUPS = "rule_groups"
TUNINGS = "rule_tunings"
CHOICES = "rule_choices"
CATALOGUE = "catalogue"
HUNTS = "hunts"
SOURCES = "sources"


class BrokenFileError(ValueError):
    """A file in the deploy repo that no longer reads as its kind.

    Attributes:
        path: The file, as ``kind/name``.
    """

    def __init__(self, cls_name: str, name: str, reason: str) -> None:
        self.path = f"{cls_name}/{name}"
        super().__init__(f"{self.path} in the deploy repo can't be read, so fix it there: {reason}")


def read[T: BaseModel](crud: GitCrud, cls_name: str, name: str, model: type[T]) -> T:
    """Read one file as *model*.

    Raises:
        ResourceNotFoundError: There is no such file.
        BrokenFileError: It doesn't read as one.
    """
    try:
        return _validated(cls_name, model, crud.get(cls_name, name))
    except STORED_YAML_ERRORS as exc:
        raise BrokenFileError(cls_name, name, load_fault(exc)) from exc


def _validated[T: BaseModel](cls_name: str, model: type[T], doc: dict) -> T:
    found = model.model_validate(doc)
    # An emptied choice would read as one that overrules nothing, and run the rule again.
    if cls_name == CHOICES and not doc:
        raise UnreadableResourceError("it is empty")
    return found


def _feed_file(_name: str, doc: dict) -> Feed:
    return _validated(FEEDS, Feed, doc)


def _group_file(_name: str, doc: dict) -> RuleGroup:
    return _validated(GROUPS, RuleGroup, doc)


def _tuning_file(_name: str, doc: dict) -> RuleTuning:
    return _validated(TUNINGS, RuleTuning, doc)


def _choice_file(_name: str, doc: dict) -> RuleChoice:
    return _validated(CHOICES, RuleChoice, doc)


def _catalogue_file(name: str, doc: dict) -> CatalogueItem | FetchRecord:
    model = FetchRecord if name.partition("/")[2] == FETCH_RECORD else CatalogueItem
    return _validated(CATALOGUE, model, doc)


@cache
def log_skipped(name: str) -> None:
    """Say once in this process that the file or branch *name* is skipped."""
    logger.warning("Rule feeds skip a name they can't use", name=name)


def listed(crud: GitCrud, cls_name: str) -> list[str]:
    """The names of a class's files, without those :func:`listed_apart` sets aside.

    Raises:
        OSError: A directory of it is there and can't be listed.
    """
    return listed_apart(crud, cls_name)[0]


def listed_apart(crud: GitCrud, cls_name: str) -> tuple[list[str], list[str]]:
    """The names of a class's files, and apart from them those no file can be read by.

    Returns:
        The usable names, and each other file as printable ``kind/name``.

    Raises:
        OSError: A directory of it is there and can't be listed.
    """

    def unlistable(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    with crud.reading():
        # The listing itself reads a directory it can't open as an empty one.
        for _ in os.walk(
            crud.repo_path / crud.resource_class(cls_name).directory, onerror=unlistable
        ):
            pass
        found = crud.list(cls_name)
    usable: list[str] = []
    skipped: list[str] = []
    for name in found:
        if crud.can_name(cls_name, name):
            usable.append(name)
            continue
        skipped.append(printable_name(f"{cls_name}/{name}"))
        log_skipped(skipped[-1])
    return usable, skipped


def item_name(feed: str, item_id: str) -> str:
    """The name of an item's catalogue file, and of its choice."""
    return f"{feed}/{item_id}"


@dataclass(frozen=True)
class FeedFiles:
    """The feed files of one revision.

    Attributes:
        feeds: Each feed, by name.
        groups: Each group, by name.
        tunings: Each tuning, by name.
        choices: Each choice, by feed and item id.
        items: Each feed's catalogue, by item id.
        fetched: Each feed's fetch record.
        broken: Each file that can't be read, and why.
        skipped: Each file whose name can't be used, so it counts for nothing.
    """

    feeds: dict[str, Feed] = field(default_factory=dict)
    groups: dict[str, RuleGroup] = field(default_factory=dict)
    tunings: dict[str, RuleTuning] = field(default_factory=dict)
    choices: dict[tuple[str, str], RuleChoice] = field(default_factory=dict)
    items: dict[str, dict[str, CatalogueItem]] = field(default_factory=dict)
    fetched: dict[str, FetchRecord] = field(default_factory=dict)
    broken: list[BrokenFileError] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def read_feed_files(crud: GitCrud) -> FeedFiles:
    """Read every feed, group, tuning, choice and catalogue file.

    The models are shared with every other reader, so no caller may change one.
    """
    return take_feed_files(crud)()


def take_feed_files(crud: GitCrud) -> Callable[[], FeedFiles]:
    """Copy the files of :func:`read_feed_files` now, and return what parses them.

    Call what it returns outside :meth:`GitCrud.reading`, so no parse holds the tree.
    """
    skipped: list[str] = []

    def take[T](cls_name: str, derive: Callable[[str, dict], T]):
        names, unusable = listed_apart(crud, cls_name)
        skipped.extend(unusable)
        return crud.taken(cls_name, names, derive)

    with crud.reading():
        feeds = take(FEEDS, _feed_file)
        groups = take(GROUPS, _group_file)
        tunings = take(TUNINGS, _tuning_file)
        choices = take(CHOICES, _choice_file)
        catalogue = take(CATALOGUE, _catalogue_file)

    def parse() -> FeedFiles:
        found = FeedFiles(skipped=list(skipped))

        def readable[T](cls_name: str, values: dict[str, T | Unreadable]):
            for name, value in values.items():
                if isinstance(value, Unreadable):
                    found.broken.append(BrokenFileError(cls_name, name, value.reason))
                else:
                    yield name, value

        found.feeds.update(readable(FEEDS, feeds()))
        found.groups.update(readable(GROUPS, groups()))
        found.tunings.update(readable(TUNINGS, tunings()))
        for name, choice in readable(CHOICES, choices()):
            feed_name, _, item_id = name.partition("/")
            found.choices[feed_name, item_id] = choice
        for name, held in readable(CATALOGUE, catalogue()):
            feed_name, _, item_id = name.partition("/")
            if isinstance(held, FetchRecord):
                found.fetched[feed_name] = held
            elif held.id != item_id:
                reason = f"it is the item {held.id!r}"
                found.broken.append(BrokenFileError(CATALOGUE, name, reason))
            else:
                found.items.setdefault(feed_name, {})[item_id] = held
        return found

    return parse


RULES = "rules"


@dataclass(frozen=True, slots=True)
class FeedRule:
    """A stored rule the engine wrote from a feed.

    Attributes:
        feed: The feed.
        item: The id of the item it was written from.
        source: The source it reads, whose generated hunt runs it.
        title: What a person knows it by.
        text: The item's text that it runs.
    """

    feed: str
    item: str
    source: str
    title: str
    text: str


def _feed_rule(_name: str, doc: dict) -> FeedRule | None:
    origin = feed_origin(doc)
    if origin is None:
        return None
    item = str(origin["item"])
    title, text = str(doc.get("name") or item), str(origin.get("text") or "")
    return FeedRule(str(origin["feed"]), item, str(origin["source"]), title, text)


def _run_by(name: str, hunt: dict) -> frozenset[str]:
    """The rules a stored hunt, where it is a generated one, runs for at least one org.

    Raises:
        ValueError: The file holds nothing.
    """
    if not hunt:
        raise ValueError("the hunt file is empty")
    if not is_generated_hunt(name, hunt):
        return frozenset()
    running = set()
    for entry in rule_entries(hunt.get("rules")):
        try:
            orgs = orgs_of(hunt, entry)
        except ValueError:
            continue
        if set(orgs.listed) - orgs.held:
            running.add(entry["rule_name"])
    return frozenset(running)


def take_feed_rules(crud: GitCrud) -> Callable[[], list[FeedRule]]:
    """Copy the rules now, and return what gives those the engine wrote from a feed."""
    with crud.reading():
        rules = crud.taken(RULES, listed(crud, RULES), _feed_rule)
    return lambda: [rule for rule in rules().values() if isinstance(rule, FeedRule)]


def take_running_rules(crud: GitCrud, feed: str) -> Callable[[], dict[str, FeedRule]]:
    """Copy the rules and hunts now, and return what works out which of *feed*'s run.

    It gives, by name, each rule that a generated hunt runs for at least one org, and every
    rule of a source whose generated hunt doesn't read.
    """
    with crud.reading():
        rules = crud.taken(RULES, listed(crud, RULES), _feed_rule)
        hunts = crud.taken(HUNTS, listed(crud, HUNTS), _run_by)

    def work_out() -> dict[str, FeedRule]:
        running: set[str] = set()
        unread: set[str] = set()
        for hunt, held in hunts().items():
            if isinstance(held, Unreadable):
                unread.add(hunt)
            else:
                running |= held
        return {
            name: rule
            for name, rule in rules().items()
            if isinstance(rule, FeedRule)
            and rule.feed == feed
            and (name in running or f"{GENERATED_HUNT_PREFIX}{rule.source}" in unread)
        }

    return work_out


def feed_item_names(crud: GitCrud, cls_name: str, feed: str) -> list[str]:
    """The names of *feed*'s files of the catalogue or of its choices."""
    return [name for name in listed(crud, cls_name) if name.partition("/")[0] == feed]
