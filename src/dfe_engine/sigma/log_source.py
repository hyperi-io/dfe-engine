#  Project:      dfe-engine
#  File:         sigma/log_source.py
#  Purpose:      Which of a source's events a Sigma rule's log source means
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Turn a Sigma rule's log source into a test of its own.

The entries are data, the naming standard's and the source's, and the source's win for every
facet they cover. A rule naming a category and a service takes the entry holding both, and
otherwise needs one for each.
"""

from collections.abc import Callable, Container, Sequence

from sigma.rule import SigmaLogSource

from dfe_engine.sigma.condition import AllOf, AnyOf, Constant, Node, Number, Text, Truth
from dfe_engine.source.models import LogSource


class UnboundLogSourceError(ValueError):
    """A source can't say which of its events a rule's log source means."""


def _key(category: str | None, service: str | None) -> tuple[str | None, str | None]:
    return (category.lower() if category else None, service.lower() if service else None)


def _is(field: str, value: str | int | bool | list[str | int | bool]) -> Node:
    match value:
        case list():
            return _either([_is(field, item) for item in value])
        case bool():
            return Truth(field, value)
        case int():
            return Number(field, "=", value)
    return Text(field, (value,))


def _either(tests: list[Node]) -> Node:
    return tests[0] if len(tests) == 1 else AnyOf(tuple(tests))


def _both(tests: list[Node]) -> Node:
    kept = [test for test in tests if not isinstance(test, Constant)]
    if not kept:
        return Constant(True)
    return kept[0] if len(kept) == 1 else AllOf(tuple(kept))


def _entry_test(
    entry: LogSource, label: str, fields: Container[str], read: Callable[[str], str]
) -> tuple[Node, set[str]]:
    if not entry.where:
        return Constant(True), set()
    # An alternative testing a field the source lacks matches none of its events.
    absent = {name for tests in entry.where for name in tests if read(name) not in fields}
    readable = [tests for tests in entry.where if absent.isdisjoint(tests)]
    if not readable:
        raise UnboundLogSourceError(
            f"the source has no field {', '.join(sorted(absent))}, which tells {label} apart"
        )
    said = [_both([_is(read(k), v) for k, v in tests.items()]) for tests in readable]
    return _either(said), absent


def log_source_test(
    standard: Sequence[LogSource],
    source: Sequence[LogSource],
    logsource: SigmaLogSource,
    fields: Container[str],
    *,
    read: Callable[[str], str] = str,
) -> tuple[Node, set[str]]:
    """Return the test of which events a log source means.

    Args:
        standard: The naming standard's entries, a later one replacing an earlier one.
        source: The source's entries, which replace the standard's.
        logsource: The rule's log source.
        fields: The fields the source has.
        read: The name each field an entry tests is read by.

    Returns:
        The test, or true for every event where the rule names no category or service, and
        the fields of the alternatives left out because the source lacks them.

    Raises:
        UnboundLogSourceError: No entry holds a category or service the rule names, or the
            source lacks a field in every alternative of one.
    """
    theirs = {_key(entry.category, entry.service): entry for entry in standard}
    own = {_key(entry.category, entry.service): entry for entry in source}
    held = theirs | own
    category, service = _key(logsource.category, logsource.service)
    keys = [key for key in ((category, None), (None, service)) if any(key)]
    pair = (category, service)
    if len(keys) == 2 and (pair in own or (pair in theirs and own.keys().isdisjoint(keys))):
        keys = [pair]
    tests: list[Node] = []
    dropped: set[str] = set()
    for key in keys:
        named = [
            f"{name} {value!r}"
            for name, value in zip(("category", "service"), key, strict=True)
            if value
        ]
        label = " of ".join(named)
        if (entry := held.get(key)) is None:
            raise UnboundLogSourceError(f"no log source entry for {label}")
        test, absent = _entry_test(entry, label, fields, read)
        tests.append(test)
        dropped |= absent
    return _both(tests), dropped
