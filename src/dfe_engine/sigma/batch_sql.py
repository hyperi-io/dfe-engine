#  Project:      dfe-engine
#  File:         sigma/batch_sql.py
#  Purpose:      Write many rules' conditions as one ClickHouse query
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Answer many rules in one read of the events.

A query a rule reads every event once a rule. Here one scan a field finds every text any
rule looks for, so an event becomes a list of the tests it passes. The rules are then
lists of test numbers, worked through one step at a time:

1. ``maybe`` holds the rules with a hit in both of their two rarest groups.
2. ``held`` keeps those with a hit in every group.
3. A rule drops out when one of its "unless" terms holds.

:mod:`dfe_engine.sigma.plain_sql` writes the reference form, and both forms give the same
answer on every event.
"""

import itertools
import math
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace

import re2
from sigma.types import SpecialChars

from dfe_engine.clickhouse.quoting import quote_literal
from dfe_engine.sigma.condition import (
    AllOf,
    AnyOf,
    Constant,
    Node,
    Not,
    Number,
    Regex,
    SameAs,
    Test,
    Text,
)
from dfe_engine.sigma.plain_sql import Column, folds_ascii, write_condition
from dfe_engine.sigma.scan_regex import scan_pattern

_MOST_WAYS = 64
"""Past this many groups an OR of ANDs is tested as it is written, not multiplied out."""

_QUIET = re2.Options()
_QUIET.log_errors = False

_WILDCARD = {SpecialChars.WILDCARD_MULTI: r"[\s\S]*", SpecialChars.WILDCARD_SINGLE: r"[\s\S]"}


@dataclass(frozen=True, slots=True)
class _Scan:
    """A pattern looked for in one text, along with every other pattern for it."""

    subject: str
    pattern: str


@dataclass(frozen=True, slots=True)
class _Check:
    """A test written out as SQL."""

    sql: str


@dataclass(frozen=True, slots=True)
class _Derived:
    """A condition worked out from the tests already found."""

    node: Node


type _Key = _Scan | _Check | _Derived
type _Group = frozenset[_Key]
"""Tests of which any one is enough."""
type _Term = frozenset[_Group]
"""Groups that must all have a hit."""


@dataclass(frozen=True, slots=True)
class _Rule:
    needs: _Term
    unless: tuple[_Term, ...]


@dataclass(frozen=True, slots=True)
class Batch:
    """One query and the rules it answers.

    Attributes:
        rules: The rules' keys. The query's ``rule`` column counts them from 1.
        sql: A SELECT of ``rule`` and the kept columns, one row a rule and event.
    """

    rules: tuple[str, ...]
    sql: str


@dataclass(slots=True)
class Batches:
    """Every rule, either in a batch or refused.

    Attributes:
        queries: The queries, in order.
        refused: Why each rule left out can't run, by its key.
    """

    queries: list[Batch] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)


def write_batches(
    conditions: Mapping[str, Node],
    columns: Mapping[str | None, Column],
    *,
    events: str,
    keep: Sequence[str],
    most_bytes: int,
) -> Batches:
    """Write the queries that answer every rule in *conditions*.

    Args:
        conditions: Each rule's condition, bound to the fields in *columns*.
        columns: Where each field is, with the whole event's text under None.
        events: The FROM clause's table or subquery, its own WHERE included.
        keep: The columns to return beside the rule. None may be named ``rule``.
        most_bytes: The longest query to write.

    Returns:
        The queries, and the rules no query of that size can answer.
    """
    done = Batches()
    for key, condition in conditions.items():
        if isinstance(condition, Constant):
            done.refused[key] = f"it matches {'every' if condition.value else 'no'} event"
        elif bad := next(filter(None, map(_fault, _tests(condition))), None):
            done.refused[key] = bad

    def write(keys: tuple[str, ...]) -> None:
        sql = _Query(columns, [conditions[key] for key in keys]).write(events, keep)
        if len(sql.encode()) <= most_bytes:
            done.queries.append(Batch(keys, sql))
        elif len(keys) == 1:
            done.refused[keys[0]] = f"its query is longer than {most_bytes} bytes"
        else:
            middle = len(keys) // 2
            write(keys[:middle])
            write(keys[middle:])

    if keys := tuple(key for key in conditions if key not in done.refused):
        write(keys)
    return done


def _tests(node: Node) -> Iterator[Test]:
    match node:
        case Constant():
            return
        case Not(child):
            yield from _tests(child)
        case AllOf(children) | AnyOf(children):
            for child in children:
                yield from _tests(child)
        case _:
            yield node


def _fault(test: Test) -> str | None:
    """Return why ClickHouse would fail on *test*, taking the whole batch with it."""
    if isinstance(test, Regex):
        try:
            re2.compile(test.pattern, _QUIET)
        except re2.error as error:
            return f"its regular expression isn't valid: {error}"
    return None


def _ways(node: Node) -> int:
    """Return how many groups *node* makes once every OR sits inside an AND."""
    match node:
        case AllOf(children):
            return sum(map(_ways, children))
        case AnyOf(children):
            return math.prod(map(_ways, children))
    return 1


class _Fields:
    """The fields one query uses, each read once under a short name."""

    def __init__(self, columns: Mapping[str | None, Column]) -> None:
        self._from = columns
        self.names: dict[str | None, str] = {}

    def __getitem__(self, name: str | None) -> Column:
        alias = self.names.setdefault(name, f"f{len(self.names)}")
        return replace(self._from[name], text=alias)

    def read(self) -> list[str]:
        """Return the SQL that reads each field used so far from the source."""
        return [f"{self._from[name].text} AS {alias}" for name, alias in self.names.items()]

    def sql(self, node: Node) -> str:
        """Return *node* in the reference form, over the short names."""
        used: dict[str | None, Column] = {}
        for test in _tests(node):
            used[test.field] = self[test.field]
            if isinstance(test, SameAs):
                used[test.other] = self[test.other]
        return write_condition(node, used)

    def plan(self, node: Node) -> _Rule:
        """Split a rule into the groups it needs and the terms that rule it out."""
        parts = node.children if isinstance(node, AllOf) else (node,)
        needs = [self._term(part) for part in parts if not isinstance(part, Not)]
        if not needs:
            return _Rule(frozenset({frozenset({_Derived(node)})}), ())
        unless: list[Node] = []
        for part in parts:
            if isinstance(part, Not):
                inner = part.child
                unless.extend(inner.children if isinstance(inner, AnyOf) else (inner,))
        return _Rule(frozenset().union(*needs), tuple(map(self._term, unless)))

    def _term(self, node: Node) -> _Term:
        if isinstance(node, AllOf):
            return frozenset().union(*map(self._term, node.children))
        if isinstance(node, AnyOf) and _ways(node) <= _MOST_WAYS:
            picks = itertools.product(*map(self._term, node.children))
            return frozenset(frozenset().union(*pick) for pick in picks)
        if isinstance(node, (AnyOf, Not, Regex, Constant)):
            return frozenset({frozenset({_Derived(node)})})
        return frozenset({frozenset({self.find(node)})})

    def find(self, test: Test) -> _Scan | _Check:
        """Return how *test* is found in an event.

        A regular expression's scan can hit too often, so ``match()`` still has to agree.
        """
        column = self[test.field]
        if not column.many:
            present = f"ifNull({column.text}, '')"
            match test:
                case Text():
                    if pattern := _text_pattern(test):
                        return _Scan(_folded(present, test), pattern)
                case Number(_, "=", int(limit)):
                    return _Scan(present, rf"^{re.escape(str(limit))}\z")
                case Regex(_, pattern):
                    if scan := scan_pattern(pattern):
                        return _Scan(present, scan)
        return _Check(self.sql(test))


def _literal(test: Text) -> str:
    return "".join(part for part in test.parts if isinstance(part, str))


def _folded(present: str, test: Text) -> str:
    if test.cased:
        return present
    return f"lower({present})" if folds_ascii(_literal(test)) else f"lowerUTF8({present})"


def _text_pattern(test: Text) -> str | None:
    """Return *test* as a scan pattern, or None where it holds no text to look for."""
    literal = _literal(test)
    if not literal or "\0" in literal:
        return None
    parts = [
        re.escape(part if test.cased else part.lower())
        if isinstance(part, str)
        else _WILDCARD[part]
        for part in test.parts
        if part
    ]
    anything = _WILDCARD[SpecialChars.WILDCARD_MULTI]
    head, tail = parts[0] != anything, parts[-1] != anything
    body = "".join(parts[not head : len(parts) - (not tail)])
    return "^" * head + body + r"\z" * tail


def _commonness(key: _Key) -> float:
    """Return a rough share of events *key* hits, so the rarest groups are tried first."""
    if not isinstance(key, _Scan):
        return 1.0
    return 2.0 ** -len(re.sub(r"\[.*?\]|\\", "", key.pattern))


def _array(rows: Iterable[Iterable[int]]) -> str:
    """Return lists of numbers as a typed literal, so an empty list has a type."""
    return f"[{','.join(f'[{",".join(map(str, row))}]' for row in rows)}]::Array(Array(UInt16))"


class _Query:
    """The numbering of one batch's tests, groups and terms."""

    def __init__(self, columns: Mapping[str | None, Column], conditions: Iterable[Node]) -> None:
        self._fields = fields = _Fields(columns)
        self._rules = rules = list(map(fields.plan, conditions))
        self._tests: dict[_Key, int] = {}
        self._groups: dict[tuple[int, ...], int] = {}
        self._terms: dict[tuple[int, ...], int] = {}

        used = dict.fromkeys(
            key
            for rule in rules
            for term in (rule.needs, *rule.unless)
            for group in term
            for key in group
        )
        self._derived = [key for key in used if isinstance(key, _Derived)]
        found = {key for key in used if not isinstance(key, _Derived)}
        for key in self._derived:
            found.update(fields.find(test) for test in _tests(key.node))
        self._scans: dict[str, list[str]] = defaultdict(list)
        for key in sorted((k for k in found if isinstance(k, _Scan)), key=str):
            self._scans[key.subject].append(key.pattern)
        self._checks = sorted((k for k in found if isinstance(k, _Check)), key=str)
        for subject, patterns in self._scans.items():
            for pattern in patterns:
                self._number(_Scan(subject, pattern))
        for key in (*self._checks, *self._derived):
            self._number(key)

    def _number(self, key: _Key) -> int:
        return self._tests.setdefault(key, len(self._tests) + 1)

    def _group(self, group: _Group) -> int:
        tests = tuple(sorted(self._tests[key] for key in group))
        return self._groups.setdefault(tests, len(self._groups) + 1)

    def _term(self, term: _Term) -> int:
        groups = tuple(sorted(map(self._group, term)))
        return self._terms.setdefault(groups, len(self._terms) + 1)

    def _derive(self, node: Node) -> str:
        """Return *node* as SQL over ``hits``."""
        match node:
            case AllOf(children) | AnyOf(children):
                joint = " AND " if isinstance(node, AllOf) else " OR "
                return f"({joint.join(map(self._derive, children))})"
            case Not(child):
                return f"(NOT {self._derive(child)})"
            case Constant(value):
                return str(int(value))
        key = self._fields.find(node)
        seen = f"has(hits, {self._tests[key]})"
        if isinstance(node, Regex) and isinstance(key, _Scan):
            return f"if({seen}, {self._fields.sql(node)}, 0)"
        return seen

    def _hits(self) -> str:
        """Return the array of the tests an event passes, the derived ones left out."""
        lists, first = [], 0
        for subject, patterns in self._scans.items():
            found = f"multiMatchAllIndices({subject}, [{','.join(map(quote_literal, patterns))}])"
            lists.append(f"arrayMap(i -> toUInt16(i + {first}), {found})")
            first += len(patterns)
        if self._checks:
            lists.append(_passed((key.sql, self._tests[key]) for key in self._checks))
        return f"arrayConcat({', '.join(lists)})"

    def _gates(self) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
        """Return the rules each test is a way in to, by their two rarest groups."""
        first: dict[int, list[int]] = defaultdict(list)
        second: dict[int, list[int]] = defaultdict(list)
        for number, rule in enumerate(self._rules, 1):
            groups = sorted(
                rule.needs, key=lambda g: (sum(map(_commonness, g)), sorted(map(str, g)))
            )
            for gate, group in ((first, groups[0]), (second, groups[1 % len(groups)])):
                for key in group:
                    gate[self._tests[key]].append(number)
        return first, second

    def write(self, events: str, keep: Sequence[str]) -> str:
        """Return the query over *events*."""
        needs = _array(sorted(map(self._group, rule.needs)) for rule in self._rules)
        unless = _array(sorted(map(self._term, rule.unless)) for rule in self._rules)
        terms = _array(self._terms)
        groups_of: dict[int, list[int]] = defaultdict(list)
        for tests, number in self._groups.items():
            for test in tests:
                groups_of[test].append(number)

        def by_test(lists: Mapping[int, list[int]], hits: str = "hits") -> str:
            table = _array(lists.get(n, ()) for n in range(1, len(self._tests) + 1))
            return f"arrayFlatten(arrayMap(x -> {table}[x], {hits}))"

        derived = _passed((self._derive(key.node), self._tests[key]) for key in self._derived)
        confirmed = {
            self._fields.names[test.field]
            for key in self._derived
            for test in _tests(key.node)
            if isinstance(test, Regex)
        }
        maybe = f"arrayIntersect({', '.join(map(by_test, self._gates()))})"
        groups = f"arrayDistinct({by_test(groups_of, 'if(empty(maybe), [], hits)')})"
        ruled_out = f"arrayDistinct(arrayFlatten(arrayMap(r -> {unless}[r], held)))"

        sql = _select((*keep, *self._fields.read()), events)
        sql = _select((*keep, *sorted(confirmed), f"{self._hits()} AS hits"), f"({sql})")
        if self._derived:
            sql = _select((*keep, f"arrayConcat(hits, {derived}) AS hits"), f"({sql})")
        sql = _select((*keep, "hits", f"{maybe} AS maybe"), f"({sql})")
        sql = _select((*keep, "maybe", f"{groups} AS groups"), f"({sql})")
        held = f"arrayFilter(r -> hasAll(groups, {needs}[r]), maybe)"
        sql = _select((*keep, "groups", f"{held} AS held"), f"({sql})")
        cut = f"arrayFilter(x -> hasAll(groups, {terms}[x]), {ruled_out})"
        sql = _select((*keep, "held", f"{cut} AS cut"), f"({sql})")
        fired = f"arrayFilter(r -> NOT hasAny(cut, {unless}[r]), held)"
        return _select((f"arrayJoin({fired}) AS rule", *keep), f"({sql})")


def _select(columns: Iterable[str], source: str) -> str:
    return f"SELECT {', '.join(columns)} FROM {source}"  # noqa: S608


def _passed(tests: Iterable[tuple[str, int]]) -> str:
    """Return the numbers of the tests that hold, each given with its SQL."""
    return f"arrayFilter(x -> x > 0, [{', '.join(f'if({t}, {n}, 0)::UInt16' for t, n in tests)}])"
