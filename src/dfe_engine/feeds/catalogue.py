#  Project:      dfe-engine
#  File:         feeds/catalogue.py
#  Purpose:      What a fetched tree changes in a feed's catalogue
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Work out a feed's catalogue from the files fetched and the catalogue there is."""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field

from dfe_engine.feeds.models import CatalogueItem, item_id_problem
from dfe_engine.feeds.types import FeedType, Item, UnreadableFileError
from dfe_engine.feeds.upstream import Deadline, Upstream, UpstreamError

MAX_ITEMS = 20_000
"""The most items one feed holds. New ones past it, by path, are left out and named."""


@dataclass(frozen=True, slots=True)
class Parsed:
    """The items of a tree.

    Attributes:
        items: Each item with the path it came from, by path.
        unread: The files whose items aren't known, and why.
        unread_text: The text of each of those that had one.
    """

    items: tuple[tuple[str, Item], ...]
    unread: dict[str, str]
    unread_text: tuple[str, ...] = ()
    textless: bool = False


@dataclass(frozen=True, slots=True)
class CatalogueChange:
    """What a fetch writes.

    Attributes:
        catalogue: Every item the feed holds after it, by id.
        writes: The items that are new or changed.
        deletions: The ids that go.
        problems: What couldn't be taken, and why.
    """

    catalogue: dict[str, CatalogueItem]
    writes: dict[str, CatalogueItem]
    deletions: tuple[str, ...]
    problems: tuple[str, ...] = field(default=())


def parse_tree(
    tree: Upstream,
    feed_type: FeedType,
    deadline: Deadline | None = None,
    *,
    max_text: int | None = None,
) -> Parsed:
    """Read every file of *tree* as *feed_type* reads it.

    Raises:
        UpstreamError: *deadline* passed first, or the items' text is over *max_text*.
    """
    deadline = deadline or Deadline()
    items: list[tuple[str, Item]] = []
    unread = dict(tree.skipped)
    texts: list[str] = []
    held = 0
    for file in tree.files:
        deadline.check()
        try:
            parsed = feed_type.parse(file.path, file.text)
        except UnreadableFileError as exc:
            unread[file.path] = str(exc)
            texts.append(file.text.casefold())
            continue
        held += sum(len(item.body) for item in parsed)
        if max_text is not None and held > max_text:
            raise UpstreamError(f"its items hold over {max_text} characters")
        items.extend((file.path, item) for item in parsed)
    return Parsed(tuple(items), unread, tuple(texts), textless=bool(tree.skipped))


def _taken(parsed: Parsed) -> tuple[dict[str, tuple[str, Item]], set[str], list[str]]:
    """Each item to take, by id, with the ids left as they were and why."""
    by_id: dict[str, list[tuple[str, Item]]] = {}
    problems: list[str] = []
    for path, item in parsed.items:
        if why := item_id_problem(item.id):
            problems.append(f"{path}: item {item.id!r} is skipped: {why}")
            continue
        by_id.setdefault(item.id, []).append((path, item))
    taken: dict[str, tuple[str, Item]] = {}
    left: set[str] = set()
    for item_id, found in sorted(by_id.items(), key=lambda entry: (entry[1][0][0], entry[0])):
        if len({item.body for _, item in found}) > 1:
            paths = " and ".join(sorted({path for path, _ in found}))
            problems.append(f"{paths} give item {item_id!r} different text: neither is taken")
            left.add(item_id)
        else:
            taken[item_id] = found[0]
    return taken, left, problems


def _kept_by_unread(
    old: Mapping[str, CatalogueItem], parsed: Parsed
) -> Callable[[CatalogueItem], bool]:
    """Whether an item that upstream no longer shows stays because a file went unread."""
    known = {item.path for item in old.values()}
    # A file left out for its size or encoding has no text that would name a moved item.
    if parsed.textless or any(path not in known for path in parsed.unread):
        return lambda item: True

    def held(item: CatalogueItem) -> bool:
        # A file that doesn't parse may be where the item moved to.
        named = item.id.casefold()
        return item.path in parsed.unread or any(named in text for text in parsed.unread_text)

    return held


def catalogue_change(
    parsed: Parsed,
    old: Mapping[str, CatalogueItem],
    *,
    edited: Collection[str],
    link: Callable[[str], str] = lambda path: "",
    moved: bool = False,
    broken: Collection[str] = (),
) -> CatalogueChange:
    """Work out the catalogue *parsed* gives, from the one there is.

    An item that a person edited stays though upstream drops it. A file that couldn't be
    read keeps the items it gave, and one at a path the catalogue doesn't know holds back
    every removal.

    Args:
        parsed: The items of the tree.
        old: The catalogue there is, by id.
        edited: The ids a person edited.
        link: Where a person reads a path upstream.
        moved: The catalogue came from another upstream, so nothing unread keeps any of it.
        broken: The ids whose stored file can't be read, so their upstream path isn't known.
    """
    taken, left, problems = _taken(parsed)
    problems += [f"{path}: {why}" for path, why in sorted(parsed.unread.items())]
    held_back = _kept_by_unread(old, parsed)

    after: dict[str, CatalogueItem] = {}
    for item_id, (path, item) in taken.items():
        if item.retired:
            continue
        after[item_id] = CatalogueItem(
            id=item_id,
            title=item.title,
            level=item.level,
            tags=list(item.tags),
            author=item.author,
            labels=dict(item.labels),
            body=item.body,
            path=path,
            link=link(path),
        )

    for item_id, item in old.items():
        if item_id in after:
            continue
        retired = item_id in taken and taken[item_id][1].retired
        if not moved and (item_id in left or (not retired and held_back(item))):
            after[item_id] = item
        elif item_id in edited:
            after[item_id] = item.model_copy(update={"dropped": True})

    gone_broken = set()
    for item_id in set(broken) - after.keys():
        retired = item_id in taken and taken[item_id][1].retired
        # Any unread file may be the one a broken item came from.
        if moved or (item_id not in left and (retired or not parsed.unread)):
            if item_id in edited:
                problems.append(f"item {item_id!r} is kept for its edit, and can't be read")
            else:
                gone_broken.add(item_id)
    kept_broken = set(broken) - after.keys() - gone_broken

    # What the catalogue already holds keeps its place, and new items fill the rest.
    if (over := len(after) + len(kept_broken) - MAX_ITEMS) > 0:
        held = old.keys() | set(broken)
        new = sorted((after[item_id].path, item_id) for item_id in after.keys() - held)
        for path, item_id in new[-over:]:
            problems.append(f"{path}: item {item_id!r} is past {MAX_ITEMS} items")
            del after[item_id]

    writes = {item_id: item for item_id, item in after.items() if old.get(item_id) != item}
    deletions = tuple(sorted((old.keys() - after.keys()) | gone_broken))
    return CatalogueChange(after, writes, deletions, tuple(problems))


def stopped_rules(
    running: Mapping[str, str],
    asked_before: Callable[[str], bool],
    asked_after: Callable[[str], bool],
) -> list[str]:
    """The rules of *running*, each with its item, that the new catalogue would stop."""
    return sorted(
        rule for rule, item in running.items() if asked_before(item) and not asked_after(item)
    )


def large_removal(stops: Sequence[str], running: int, *, rules: int, share: float) -> bool:
    """Whether stopping *stops* of *running* rules needs a person's say."""
    return len(stops) > rules and len(stops) > running * share
