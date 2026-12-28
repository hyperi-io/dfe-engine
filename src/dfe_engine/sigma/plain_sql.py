#  Project:      dfe-engine
#  File:         sigma/plain_sql.py
#  Purpose:      Write a rule condition as ClickHouse SQL, one test at a time
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The plain ClickHouse form of a rule condition.

Each test is written by itself against the field's text, with no index, batching or
type shortcut. It is the form every faster one is checked against, so it has to be
right before it is quick. No test here can throw on a value it doesn't expect.
"""

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, IPv6Network
from typing import Protocol

from sigma.types import SpecialChars

from dfe_engine.clickhouse.quoting import quote_literal
from dfe_engine.sigma.condition import (
    AllOf,
    AnyOf,
    Constant,
    Empty,
    Missing,
    Network,
    Node,
    Not,
    Number,
    Regex,
    SameAs,
    Text,
    Truth,
)

_ELEMENT, _OTHER = "__e", "__o"
"""Lambda arguments, which no column may share a name with."""
_LIKE_SPECIAL = str.maketrans({"\\": "\\\\", "%": "\\%", "_": "\\_"})
_LIKE_WILDCARD = {SpecialChars.WILDCARD_MULTI: "%", SpecialChars.WILDCARD_SINGLE: "_"}
_LOWER_LEAVES = ("\u017f\u212a", "sk")
"""The long s and the Kelvin sign, which a match that ignores case takes for s and k."""

_MAPPED = IPv6Network("::ffff:0:0/96")
"""Where an IPv6 column holds IPv4 addresses."""


@dataclass(frozen=True, slots=True)
class Column:
    """Where a source keeps a field.

    Attributes:
        text: SQL for the field as a string, NULL where the event has none. With
            *many* it is an array of strings.
        many: Whether the field holds a list, which passes a test on any one value.
        missing: SQL for whether the event has no such field, where a NULL *text*
            doesn't say so.
    """

    text: str
    many: bool = False
    missing: str | None = None


class Columns(Protocol):
    """Where each field is, with the whole event's text under None."""

    def __getitem__(self, name: str | None, /) -> Column:
        """Return how to read one field."""
        ...


def write_condition(condition: Node, columns: Columns) -> str:
    """Write *condition* as a ClickHouse expression that is 0 or 1, never NULL.

    Args:
        condition: The condition, bound to the fields in *columns*.
        columns: Where each field is.

    Returns:
        The expression, for a WHERE clause.
    """
    match condition:
        case Constant(value):
            return "1" if value else "0"
        case Not(child):
            return f"(NOT {write_condition(child, columns)})"
        case AllOf(children) | AnyOf(children):
            joint = " AND " if isinstance(condition, AllOf) else " OR "
            return f"({joint.join(write_condition(child, columns) for child in children)})"
        case Missing(name):
            return _absent(columns[name])
        case Empty(name):
            return _empty(columns[name])
        case SameAs():
            return _same(condition, columns)
    column = columns[condition.field]
    if column.many:
        test = _test(condition, _ELEMENT)
        return f"arrayExists({_ELEMENT} -> ifNull({test}, 0), {column.text})"
    return f"ifNull({_test(condition, column.text)}, 0)"


def _absent(column: Column) -> str:
    """Return SQL for whether the event has no such field."""
    if column.missing:
        return column.missing
    return f"empty({column.text})" if column.many else f"({column.text} IS NULL)"


def _empty(column: Column) -> str:
    """Return SQL for whether the field is absent or holds the empty string."""
    if column.many:
        blank = f"arrayExists({_ELEMENT} -> ifNull({_ELEMENT} = '', 0), {column.text})"
    else:
        blank = f"ifNull({column.text} = '', 0)"
    return f"({_absent(column)} OR {blank})"


def folds_ascii(value: str) -> bool:
    """Return whether folding ASCII letters alone is enough to compare with *value*."""
    return value.isascii() or not any(c.lower() != c.upper() for c in value if not c.isascii())


def file_name(test: Text) -> tuple[str, str] | None:
    r"""Return the separator and name of a test for one file name, such as ``*\cmd.exe``.

    A whole value or a whole file name folds case as Windows does when it compares names.
    Text inside a field also takes a long s for an s and a Kelvin sign for a k.
    """
    match test.parts:
        case (SpecialChars.WILDCARD_MULTI, str(tail)) if tail[:1] in ("\\", "/"):
            separator, name = tail[0], tail[1:]
            return (separator, name) if name and separator not in name else None
    return None


def _folded(text: str, *, cased: bool, ascii_only: bool) -> str:
    if cased:
        return text
    return f"lower({text})" if ascii_only else f"lowerUTF8({text})"


def _test(node: Text | Regex | Number | Truth | Network, text: str) -> str:
    match node:
        case Text():
            return _text(node, text)
        case Regex(_, pattern):
            return f"match({text}, {quote_literal(pattern)})"
        case Number(_, "=", int(limit)):
            return f"{text} = {quote_literal(str(limit))}"
        case Number(_, operator, limit):
            return f"toFloat64OrNull({text}) {operator} {limit}"
        case Truth(_, value):
            # A UInt8 column holds a boolean as 0 or 1.
            return f"lower({text}) IN {('true', '1') if value else ('false', '0')}"
        case Network(_, first, last):
            low, high = (f"toIPv6({quote_literal(_as_v6(end))})" for end in (first, last))
            inside = f"toIPv6OrNull({text}) BETWEEN {low} AND {high}"
            # ClickHouse maps an IPv4 address into IPv6, so an IPv6 range could take it.
            reaches_ipv4 = first.version == 6 and first <= _MAPPED[-1] and last >= _MAPPED[0]
            return f"({inside} AND NOT isIPv4String({text}))" if reaches_ipv4 else inside


def _as_v6(address: IPv4Address | IPv6Address) -> str:
    """Return the address as an IPv6 column holds it, an IPv4 one mapped."""
    return f"::ffff:{address}" if address.version == 4 else str(address)


def _text(node: Text, text: str) -> str:
    plain = [part for part in node.parts if isinstance(part, str)]
    whole = len(plain) == len(node.parts)
    fold: dict[int, int] = {}
    if not (whole or node.cased or file_name(node)):
        odd, letters = _LOWER_LEAVES
        fold = str.maketrans(odd, letters)
        text = f"translateUTF8({text}, {quote_literal(odd)}, {quote_literal(letters)})"
    subject = _folded(text, cased=node.cased, ascii_only=folds_ascii("".join(plain)))
    if whole:
        operator, value = "=", "".join(plain)
    else:
        operator = "LIKE"
        value = "".join(
            part.translate(_LIKE_SPECIAL) if isinstance(part, str) else _LIKE_WILDCARD[part]
            for part in node.parts
        )
    return f"{subject} {operator} {quote_literal(value if node.cased else value.lower().translate(fold))}"


def _same(node: SameAs, columns: Columns) -> str:
    held = [columns[name] for name in (node.field, node.other)]
    one, other = (
        _folded(element if column.many else column.text, cased=node.cased, ascii_only=False)
        for element, column in zip((_ELEMENT, _OTHER), held, strict=True)
    )
    test = {
        "whole": f"{one} = {other}",
        "start": f"startsWith({one}, {other})",
        "end": f"endsWith({one}, {other})",
        "anywhere": f"position({one}, {other}) > 0",
    }[node.place]
    test = f"ifNull({test}, 0)"
    for element, column in zip((_ELEMENT, _OTHER), held, strict=True):
        if column.many:
            test = f"arrayExists({element} -> {test}, {column.text})"
    return test
