#  Project:      dfe-engine
#  File:         sigma/bound_condition.py
#  Purpose:      A rule condition, bound to a source's columns, as a rule file holds it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Write a bound condition to a rule file and read it back.

The hunt runner runs what the block says, so it needs no parser, naming standard or source
definition. Each test is a mapping with one key, such as ``{regex: {field: Image, pattern: a+}}``,
and a constant is a plain true or false. Text is a list of literal parts, with a wildcard as
``{wildcard: "*"}`` so it can't be taken for the character.

``where_clause`` holds the same condition as SQL for a person to read. The block has a hash
of that text and of itself, so where someone edited either, the rule runs by the SQL.
"""

import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter

from dfe_engine.sigma.nodes import (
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
    Test,
    Text,
    Truth,
    tests_of,
)
from dfe_engine.sigma.plain_sql import Column, Columns

FORM = 1
"""The form :func:`to_yaml` writes."""

_MOST_NESTED = 50

_NAMES: Mapping[type[Test], str] = {
    Text: "text",
    Regex: "regex",
    Number: "number",
    Truth: "boolean",
    Network: "network",
    SameAs: "same_as",
    Missing: "missing",
    Empty: "empty",
}
_TESTS: Mapping[str, TypeAdapter[Any]] = {name: TypeAdapter(test) for test, name in _NAMES.items()}
_COLUMN = TypeAdapter(Column)


@dataclass(frozen=True, slots=True)
class BoundCondition:
    """A rule's condition and where its source keeps each field.

    Attributes:
        log_source: Which events its log source means, true for every one.
        condition: What it tests in them.
        fields: Where each field either of those tests is, None for the whole event's text.
        digest: The hash of all of it and the ``where_clause`` written with it.
    """

    log_source: Node
    condition: Node
    fields: Mapping[str | None, Column]
    digest: str


def where_hash(where_clause: str) -> str:
    """Return a short hash of a generated WHERE clause, to tell an edited one by."""
    return hashlib.sha256(where_clause.encode()).hexdigest()[:16]


def _digest(block: Mapping[str, Any], where_clause: str) -> str:
    held = {key: value for key, value in block.items() if key != "digest"}
    return where_hash(json.dumps([where_clause, held], sort_keys=True))


def to_yaml(
    log_source: Node, condition: Node, columns: Columns, where_clause: str
) -> dict[str, Any]:
    """Return the block a rule file holds.

    Args:
        log_source: Which events the rule's log source means.
        condition: What the rule tests in them.
        columns: Where the source keeps each field either tests.
        where_clause: The two as SQL, as the rule file holds it.

    Raises:
        ValueError: The condition is nested deeper than a rule file can hold.
    """
    tested = {*_tested(log_source), *_tested(condition)}
    block = {
        "form": FORM,
        "log_source": _written(log_source),
        "condition": _written(condition),
        "fields": [
            {"name": name, **_COLUMN.dump_python(columns[name], exclude_defaults=True)}
            for name in sorted(tested, key=lambda name: (name is None, name))
        ],
    }
    return {**block, "digest": _digest(block, where_clause)}


def from_yaml(block: Any, where_clause: str) -> BoundCondition | None:
    """Read the block back, or return None where it or the *where_clause* was edited.

    Raises:
        ValueError: The block has another form, or isn't one :func:`to_yaml` writes.
    """
    if not isinstance(block, dict):
        raise ValueError("the bound condition isn't a mapping")
    try:
        edited = block.get("digest") != _digest(block, where_clause)
    except (TypeError, ValueError, RecursionError) as exc:
        raise _unreadable(exc) from exc
    return None if edited else read_block(block)


def read_block(block: Any) -> BoundCondition:
    """Read a block as the converter just wrote it, with no rule file to compare it with.

    Raises:
        ValueError: The block has another form, or isn't one :func:`to_yaml` writes.
    """
    if not isinstance(block, dict):
        raise ValueError("the bound condition isn't a mapping")
    try:
        if (form := block["form"]) != FORM or not isinstance(form, int) or form is True:
            raise ValueError(f"it has form {form!r}, and this runner reads {FORM}")
        found: dict[str | None, Column] = {}
        for entry in block["fields"]:
            values = dict(entry)
            name = values.pop("name")
            found[name] = _strictly(_COLUMN, values)
            if not found[name].text.strip():
                raise ValueError(f"it has no column for {name}")
        log_source, condition = _read(block["log_source"]), _read(block["condition"])
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise _unreadable(exc) from exc
    if absent := {*_tested(log_source), *_tested(condition)} - found.keys():
        raise ValueError(f"the bound condition has no column for {', '.join(map(str, absent))}")
    return BoundCondition(log_source, condition, found, str(block.get("digest") or ""))


def _unreadable(exc: Exception) -> ValueError:
    return ValueError(f"the bound condition can't be read: {type(exc).__name__}: {exc}")


def _tested(node: Node) -> Iterator[str | None]:
    """The fields a condition tests."""
    for test in tests_of(node):
        yield test.field
        if isinstance(test, SameAs):
            yield test.other


def _written(node: Node, deep: int = 1) -> Any:
    if deep > _MOST_NESTED:
        raise ValueError(f"the condition is nested more than {_MOST_NESTED} deep")
    match node:
        case Constant(value):
            return value
        case Not(child):
            return {"not": _written(child, deep + 1)}
        case AllOf(children):
            return {"all": [_written(child, deep + 1) for child in children]}
        case AnyOf(children):
            return {"any": [_written(child, deep + 1) for child in children]}
    name = _NAMES[type(node)]
    return {name: _TESTS[name].dump_python(node, mode="json", exclude_defaults=True)}


def _strictly[T](held: TypeAdapter[T], values: Any) -> T:
    """Read *values* with no type changed for another, as JSON so a list can be a tuple."""
    return held.validate_json(json.dumps(values), strict=True, extra="forbid")


def _read(written: Any) -> Node:
    match written:
        case bool():
            return Constant(written)
        case {"not": child, **others} if not others:
            return Not(_read(child))
        case {"all": [_, *_] as children, **others} if not others:
            return AllOf(tuple(map(_read, children)))
        case {"any": [_, *_] as children, **others} if not others:
            return AnyOf(tuple(map(_read, children)))
        case dict() if len(written) == 1 and (name := next(iter(written))) in _TESTS:
            return _strictly(_TESTS[name], written[name])
    raise ValueError(f"this isn't a test: {written!r:.80}")
