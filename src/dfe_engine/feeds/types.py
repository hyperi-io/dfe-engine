#  Project:      dfe-engine
#  File:         feeds/types.py
#  Purpose:      What a feed type gives: the items of a file, and a condition for a source
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A feed type reads a feed's files and binds an item to a source. Nothing else knows it."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import yaml

from dfe_engine.yaml_utils import yaml_keeps


@dataclass(frozen=True, slots=True)
class Item:
    """One item of a feed, as its type read it.

    Attributes:
        id: What names it for good.
        body: Its text, which the type binds.
        title: A line that says what it is.
        level: The severity its rule takes, ``low`` to ``critical``, or empty.
        tags: Its tags.
        author: Who wrote it.
        labels: What a group matches on.
        retired: Upstream has withdrawn it.
    """

    id: str
    body: str
    title: str = ""
    level: str = ""
    tags: tuple[str, ...] = ()
    author: str = ""
    labels: Mapping[str, str] = field(default_factory=dict)
    retired: bool = False


class UnreadableFileError(ValueError):
    """A file the type can't read, so what it holds isn't known."""


def storable(data: Any) -> bool:
    """Whether a file of the deploy repo can hold *data* and an answer can send it."""
    text = json.dumps(data, ensure_ascii=False, default=str)
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    # NEL is the one character of a string a write refuses, and asking about it is slow.
    return "\x85" not in text or yaml_keeps(data)


def printable(text: str) -> str:
    """*text* with what no file or answer can carry as an escape."""
    return text.encode("utf-8", "backslashreplace").decode().replace("\x85", "\\x85")


class StrictLoader(yaml.SafeLoader):
    """The safe loader, refusing a mapping that says one key twice."""

    def __init__(self, stream: Any) -> None:
        """Read *stream*."""
        super().__init__(stream)
        self._checked: set[yaml.Node] = set()
        self._merged = 0

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        """Merge in the node's merge keys, once no key of it is said twice."""
        # Checked before the merge rewrites the node, as overriding a merged key is meant.
        if node not in self._checked:
            self._checked.add(node)
            said = [(k.tag, k.value) for k, _ in node.value if isinstance(k, yaml.ScalarNode)]
            if len(said) != len(set(said)):
                raise yaml.constructor.ConstructorError(
                    None, None, "a key is repeated", node.start_mark
                )
            self._count_merged(node)
        super().flatten_mapping(node)

    def _count_merged(self, node: yaml.MappingNode) -> None:
        # Counted ahead of the merge, as many merges of one large mapping outgrow the text.
        for key, value in node.value:
            if key.tag != "tag:yaml.org,2002:merge":
                continue
            for merged in value.value if isinstance(value, yaml.SequenceNode) else [value]:
                if not isinstance(merged, yaml.MappingNode):
                    continue
                self.flatten_mapping(merged)
                self._merged += len(merged.value)
                if self._merged > MAX_NODES:
                    raise yaml.constructor.ConstructorError(
                        None,
                        None,
                        f"its merge keys take in over {MAX_NODES} values",
                        key.start_mark,
                    )


MAX_NESTING = 50
"""The deepest a file's data may nest."""

MAX_NODES = 200_000
"""The most values a file's data may hold, counted each time one is referred to."""

MAX_TEXT = 4 * 1024**2
"""The most characters of values and keys a file's data may hold, counted the same way."""


def refuse_deep(
    data: Any, seen: int = 0, text: int = 0, *, most_text: int = MAX_TEXT
) -> tuple[int, int]:
    """Refuse parsed data past :data:`MAX_NESTING`, :data:`MAX_NODES` or *most_text*.

    Args:
        data: What was parsed.
        seen: The values counted before it.
        text: The characters counted before it.
        most_text: The most characters of values and keys it may hold.

    Returns:
        Both counts with *data* added.

    Raises:
        UnreadableFileError: It is.
    """
    stack = [(data, 1)]
    while stack:
        node, depth = stack.pop()
        seen += 1
        if seen > MAX_NODES:
            # YAML aliases repeat a value, so a small file can stand for billions of them.
            raise UnreadableFileError(f"it holds over {MAX_NODES} values")
        if isinstance(node, dict):
            text += sum(len(str(key)) for key in node)
            children = node.values()
        elif isinstance(node, list | tuple | set):
            children = node
        else:
            text += len(node if isinstance(node, str) else str(node))
            children = ()
        # One long string referred to often is small to read and vast to write out.
        if text > most_text:
            raise UnreadableFileError(f"it holds over {most_text} characters")
        if children and depth > MAX_NESTING:
            raise UnreadableFileError(f"it nests deeper than {MAX_NESTING}")
        stack.extend((child, depth + 1) for child in children)
    return seen, text


@dataclass(frozen=True, slots=True)
class SourceView:
    """A source as binding and the pass see it.

    Attributes:
        name: The source's label.
        database: The database of its table.
        table: Its table.
        columns: The table's columns.
        definition: What a type needs besides to bind, which the pass never reads.
        column_types: The ClickHouse type of each column, where the type needs it.
    """

    name: str
    database: str
    table: str
    columns: frozenset[str]
    definition: Any = None
    column_types: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Bound:
    """A condition bound to a source's columns.

    Attributes:
        block: What the rule file holds as ``bound_condition``, which the hunt runner reads.
        where_clause: The condition as SQL, for a person to read.
        columns: The columns it reads.
        missing: The fields of the item the source lacks, which the condition goes without.
    """

    block: Mapping[str, Any]
    where_clause: str
    columns: frozenset[str]
    missing: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Waiting:
    """The source can't answer it yet: it has no such events, or lacks a field."""

    reason: str


@dataclass(frozen=True, slots=True)
class Rejected:
    """No source like this one ever could."""

    reason: str


type Binding = Bound | Waiting | Rejected


@dataclass(frozen=True, slots=True)
class Tuning:
    """A person's exclusion, joined to the condition of each rule it touches.

    Attributes:
        name: The name of its file.
        text: Its Sigma Filter, as JSON.
        held: What was parsed of the text, which the type reads.
    """

    name: str
    text: str
    held: Any = field(default=None, compare=False, repr=False)


class FeedType(Protocol):
    """How one type of feed is read and bound."""

    @property
    def suffixes(self) -> tuple[str, ...]:
        """The suffixes of the files of a feed this type reads."""
        ...

    def parse(self, path: str, text: str) -> Sequence[Item]:
        """Return the items of one file.

        Raises:
            UnreadableFileError: The file can't be read.
        """
        ...

    def describe(self, body: str) -> Item:
        """Return what an item's text says of itself, for a text :meth:`bind` has bound."""
        ...

    def touches(self, tuning: Tuning, item: Item) -> bool:
        """Return whether *tuning* applies to *item*, from its id, labels and body."""
        ...

    def bind(self, body: str, tunings: Sequence[Tuning], source: SourceView) -> Binding:
        """Bind an item's text to *source*, matching only what every tuning lets through."""
        ...

    def is_edited(self, block: Mapping[str, Any], where_clause: str) -> bool:
        """Return whether a rule file's condition isn't the one :meth:`bind` wrote."""
        ...

    def for_pass(self) -> FeedType:
        """Return the type to bind one pass with, which may resolve each source once."""
        return self
