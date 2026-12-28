#  Project:      dfe-engine
#  File:         sigma/nodes.py
#  Purpose:      The typed tests a rule condition is made of
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A rule condition as a tree of typed tests.

Nothing here knows about Sigma, so what runs a stored condition imports no parser.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
from typing import Literal

type Test = Text | Regex | Number | Truth | Network | SameAs | Missing | Empty
type Node = Constant | AllOf | AnyOf | Not | Test
type Part = str | Wildcard
type Place = Literal["whole", "start", "end", "anywhere"]


@dataclass(frozen=True, slots=True)
class Wildcard:
    """Text a pattern doesn't spell out: ``*`` for any at all, ``?`` for one character."""

    wildcard: Literal["*", "?"]


ANY, ONE = Wildcard("*"), Wildcard("?")


@dataclass(frozen=True, slots=True)
class Constant:
    """A condition that is the same for every event."""

    value: bool


@dataclass(frozen=True, slots=True)
class AllOf:
    """True when every child is."""

    children: tuple[Node, ...]


@dataclass(frozen=True, slots=True)
class AnyOf:
    """True when any child is."""

    children: tuple[Node, ...]


@dataclass(frozen=True, slots=True)
class Not:
    """True when the child is false."""

    child: Node


@dataclass(frozen=True, slots=True)
class Text:
    """The field's text fits the pattern, end to end.

    Attributes:
        field: The field, or None for the whole event's text.
        parts: Literal text and wildcards, in order.
        cased: Whether letter case counts.
    """

    field: str | None
    parts: tuple[Part, ...]
    cased: bool = False


@dataclass(frozen=True, slots=True)
class Regex:
    """The RE2 pattern is found in the field's text.

    Attributes:
        field: The field, or None for the whole event's text.
        pattern: The pattern, its flags included.
    """

    field: str | None
    pattern: str


@dataclass(frozen=True, slots=True)
class Number:
    """The field is a number on the stated side of the limit."""

    field: str
    operator: Literal["=", "!=", "<", "<=", ">", ">="]
    limit: int | float


@dataclass(frozen=True, slots=True)
class Truth:
    """The field is the given boolean."""

    field: str
    value: bool


@dataclass(frozen=True, slots=True)
class Network:
    """The field is an address from *first* to *last*."""

    field: str
    first: IPv4Address | IPv6Address
    last: IPv4Address | IPv6Address

    def __post_init__(self) -> None:
        """Refuse a range from an address of one family to one of the other."""
        if self.first.version != self.last.version:
            raise ValueError(f"no range goes from {self.first} to {self.last}")


@dataclass(frozen=True, slots=True)
class SameAs:
    """The field holds another field's text at the given place."""

    field: str
    other: str
    place: Place
    cased: bool = False


@dataclass(frozen=True, slots=True)
class Missing:
    """The event has no such field."""

    field: str


@dataclass(frozen=True, slots=True)
class Empty:
    """The field's value is empty, or the event has no such field.

    An ingest transform may drop an empty value, so the two look the same.
    """

    field: str


def tests_of(node: Node) -> Iterator[Test]:
    """Return every test in a condition."""
    match node:
        case Constant():
            return
        case Not(child):
            yield from tests_of(child)
        case AllOf(children) | AnyOf(children):
            for child in children:
                yield from tests_of(child)
        case _:
            yield node
