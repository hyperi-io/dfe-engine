#  Project:      dfe-engine
#  File:         feeds/store.py
#  Purpose:      Read the feed, group, choice and catalogue files of the deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where the files of rule feeds are, and reading them from one revision."""

import os
from dataclasses import dataclass, field

from pydantic import BaseModel

from dfe_engine.feeds.models import (
    FETCH_RECORD,
    CatalogueItem,
    Feed,
    FetchRecord,
    RuleChoice,
    RuleGroup,
)
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.hunts.customers import orgs_of
from dfe_engine.hunts.rule_names import feed_origin, is_generated_hunt, rule_entries
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

FEEDS = "feeds"
GROUPS = "rule_groups"
CHOICES = "rule_choices"
CATALOGUE = "catalogue"
HUNTS = "hunts"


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
        doc = crud.get(cls_name, name)
        found = model.model_validate(doc)
    except STORED_YAML_ERRORS as exc:
        raise BrokenFileError(cls_name, name, str(exc)[:200]) from exc
    # An emptied choice would read as one that overrules nothing, and run the rule again.
    if cls_name == CHOICES and not doc:
        raise BrokenFileError(cls_name, name, "it is empty")
    return found


def listed(crud: GitCrud, cls_name: str) -> list[str]:
    """The names of a class's files.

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
        return crud.list(cls_name)


def item_name(feed: str, item_id: str) -> str:
    """The name of an item's catalogue file, and of its choice."""
    return f"{feed}/{item_id}"


@dataclass(frozen=True)
class FeedFiles:
    """The feed files of one revision.

    Attributes:
        feeds: Each feed, by name.
        groups: Each group, by name.
        choices: Each choice, by feed and item id.
        items: Each feed's catalogue, by item id.
        fetched: Each feed's fetch record.
        broken: Each file that can't be read, and why.
    """

    feeds: dict[str, Feed] = field(default_factory=dict)
    groups: dict[str, RuleGroup] = field(default_factory=dict)
    choices: dict[tuple[str, str], RuleChoice] = field(default_factory=dict)
    items: dict[str, dict[str, CatalogueItem]] = field(default_factory=dict)
    fetched: dict[str, FetchRecord] = field(default_factory=dict)
    broken: list[BrokenFileError] = field(default_factory=list)


def read_feed_files(crud: GitCrud) -> FeedFiles:
    """Read every feed, group, choice and catalogue file."""
    found = FeedFiles()

    def take[T: BaseModel](cls_name: str, name: str, model: type[T]) -> T | None:
        try:
            return read(crud, cls_name, name, model)
        except BrokenFileError as exc:
            found.broken.append(exc)
            return None

    with crud.reading():
        for name in listed(crud, FEEDS):
            if (feed := take(FEEDS, name, Feed)) is not None:
                found.feeds[name] = feed
        for name in listed(crud, GROUPS):
            if (group := take(GROUPS, name, RuleGroup)) is not None:
                found.groups[name] = group
        for name in listed(crud, CHOICES):
            feed_name, _, item_id = name.partition("/")
            if (choice := take(CHOICES, name, RuleChoice)) is not None:
                found.choices[feed_name, item_id] = choice
        for name in listed(crud, CATALOGUE):
            feed_name, _, item_id = name.partition("/")
            if item_id == FETCH_RECORD:
                if (record := take(CATALOGUE, name, FetchRecord)) is not None:
                    found.fetched[feed_name] = record
            elif (item := take(CATALOGUE, name, CatalogueItem)) is not None:
                if item.id != item_id:
                    found.broken.append(
                        BrokenFileError(CATALOGUE, name, f"it is the item {item.id!r}")
                    )
                    continue
                found.items.setdefault(feed_name, {})[item_id] = item
    return found


RULES = "rules"


def engine_rules(crud: GitCrud, feed: str) -> dict[str, str]:
    """The rules the engine wrote from *feed*, each with its item. A file that can't be read is none."""
    found: dict[str, str] = {}
    with crud.reading():
        for name in listed(crud, RULES):
            try:
                origin = feed_origin(crud.get(RULES, name))
            except STORED_YAML_ERRORS:
                continue
            if origin is not None and origin["feed"] == feed:
                found[name] = str(origin["item"])
    return found


def running_rules(crud: GitCrud, feed: str) -> dict[str, str]:
    """The rules of *feed* that a generated hunt runs for at least one org, with their items."""
    running: set[str] = set()
    with crud.reading():
        written = engine_rules(crud, feed)
        for name in listed(crud, HUNTS):
            try:
                hunt = crud.get(HUNTS, name)
            except STORED_YAML_ERRORS:
                continue
            if not is_generated_hunt(name, hunt):
                continue
            for entry in rule_entries(hunt.get("rules")):
                try:
                    orgs = orgs_of(hunt, entry)
                except ValueError:
                    continue
                if set(orgs.listed) - orgs.held:
                    running.add(entry["rule_name"])
    return {rule: item for rule, item in written.items() if rule in running}


def feed_item_names(crud: GitCrud, cls_name: str, feed: str) -> list[str]:
    """The names of *feed*'s files of the catalogue or of its choices."""
    return [name for name in listed(crud, cls_name) if name.partition("/")[0] == feed]
