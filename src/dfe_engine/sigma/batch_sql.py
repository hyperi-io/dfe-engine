#  Project:      dfe-engine
#  File:         sigma/batch_sql.py
#  Purpose:      Write many rules' conditions as one ClickHouse query
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Answer many rules in one read of the events.

A query a rule reads every event once a rule. Here one scan a field finds every text any
rule looks for, and a lookup finds a whole value or a file name, so an event becomes a list
of the tests it passes. The rules are then lists of test numbers, worked through one step
at a time:

1. The late patterns, which are all that isn't plain text, are looked for in the events
   where one of them can still matter.
2. ``maybe`` holds the rules with a hit in both of their two rarest groups.
3. ``held`` keeps those with a hit in every group.
4. A rule drops out when one of its "unless" terms holds.

:mod:`dfe_engine.sigma.plain_sql` writes the reference form, and both forms give the same
answer on every event.

Rules that fit one query are read once. Past that, most rules name a program, and those go
in batches of their own, which drop every other event before they read the longer fields.
Rules with a regular expression go last, because one slows the scan it is in.

Vectorscan is quick while every pattern is plain text of a few characters. One regular
expression, anchor or single character beside them slows the whole scan, so those are the
late patterns. A query's scans are each written to a cache slot of their own, which
:mod:`dfe_engine.sigma.pattern_cache` describes.
"""

import itertools
import math
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace

import re2
from sigma.types import SpecialChars

from dfe_engine.clickhouse.quoting import quote_identifier, quote_literal
from dfe_engine.sigma.condition import (
    AllOf,
    AnyOf,
    Constant,
    Empty,
    Missing,
    Node,
    Not,
    Number,
    Place,
    Regex,
    SameAs,
    Test,
    Text,
)
from dfe_engine.sigma.pattern_cache import Slots, quote_meta
from dfe_engine.sigma.plain_sql import (
    Column,
    Columns,
    file_name,
    folds_ascii,
    write_condition,
)
from dfe_engine.sigma.scan_regex import scan_pattern

_MOST_WAYS = 64
"""Past this many groups an OR of ANDs is tested as it is written, not multiplied out."""

_MOST_BRANCHES = 64
"""Past this many branches a rule's ORs are tested as they are written."""

_EVERYDAY = (
    "c:\\windows\\system32\\",
    "c:\\program files (x86)\\",
    "c:\\program files\\",
    "c:\\users\\",
    "nt authority\\system",
    "/usr/local/bin/",
    "/usr/sbin/",
    "/applications/",
)
"""Ordinary events are full of these, so a text found inside one tells little."""

_COUNT = re.compile(r"\{\s*\d")
"""ClickHouse takes ``{60}`` for a repeat too long to scan for, even once it is quoted."""

_LEAST_TEXT = 3
"""A shorter text hits so often that it slows the scan it is in."""

_MOST_STATES = 500
"""Vectorscan refuses a pattern past its state limit, which would fail the whole query."""
_WILDCARD_STATES = 7
"""A wildcard takes any character, and its states are counted by byte."""

_MOST_NUMBERS = 2**16 - 1
"""Tests, groups, terms and rules are numbered in UInt16."""

_ALIASES = frozenset({"rule", "hits", "maybe", "groups", "held", "cut"})

_QUIET = re2.Options()
_QUIET.log_errors = False

_PLACES: tuple[Place, ...] = ("anywhere", "start", "end")

_SMALL = {ord(c): c.lower() for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"} | {0x17F: "s", 0x212A: "k"}
"""The letters :func:`_small` writes in SQL, with the long s and the Kelvin sign."""

_WILDCARD = {SpecialChars.WILDCARD_MULTI: r"[\s\S]*", SpecialChars.WILDCARD_SINGLE: r"[\s\S]"}


@dataclass(frozen=True, slots=True)
class _Plain:
    """A text looked for in one field whatever its case, along with every other."""

    subject: str
    text: str
    place: Place = "anywhere"


@dataclass(frozen=True, slots=True)
class _Scan:
    """A late pattern, looked for in one field along with every other.

    ``holds`` is a text every match holds, or nothing.
    """

    subject: str
    pattern: str
    folded: bool = False
    ends: bool = False
    confirm: bool = False
    holds: str = ""


@dataclass(frozen=True, slots=True)
class _Value:
    """A value an expression may give, looked up along with every other."""

    subject: str
    value: str


@dataclass(frozen=True, slots=True)
class _Check:
    """A test written out as SQL."""

    sql: str


@dataclass(frozen=True, slots=True)
class _Derived:
    """A condition worked out from the tests already found."""

    node: Node


type _Key = _Plain | _Scan | _Value | _Check | _Derived
type _Group = frozenset[_Key]
"""Tests of which any one is enough."""
type _Term = frozenset[_Group]
"""Groups that must all have a hit."""


@dataclass(frozen=True, slots=True)
class _Rule:
    """One way a rule can match. A rule with an OR of whole branches has several."""

    needs: _Term
    unless: tuple[_Term, ...]

    def and_(self, other: _Rule) -> _Rule:
        return _Rule(self.needs | other.needs, self.unless + other.unless)

    def named(self) -> _Group | None:
        """Return a group found by lookups alone, the rarest of them, or None."""
        groups = [g for g in self.needs if all(isinstance(key, _Value) for key in g)]
        return min(groups, key=_rarity, default=None)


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
    columns: Columns,
    *,
    events: str,
    keep: Sequence[str],
    most_bytes: int,
) -> Batches:
    """Write the queries that answer every rule in *conditions*.

    Args:
        conditions: Each rule's condition, bound to the fields in *columns*.
        columns: Where each field is.
        events: The table to read, or a subquery in its brackets.
        keep: The columns to return beside the rule.
        most_bytes: The longest query to write.

    Returns:
        The queries, and the rules no query of that size can answer.

    Raises:
        ValueError: A column in *keep* has a name the query uses itself.
    """
    if taken := {name for name in keep if name in _ALIASES or name.startswith("__")}:
        raise ValueError(f"the query uses these names itself: {', '.join(sorted(taken))}")
    kept = tuple(map(quote_identifier, keep))
    done = Batches()
    for key, condition in conditions.items():
        if isinstance(condition, Constant):
            done.refused[key] = f"it matches {'every' if condition.value else 'no'} event"
        elif bad := next(filter(None, (_fault(t, columns) for t in _tests(condition))), None):
            done.refused[key] = bad

    def write(keys: tuple[str, ...]) -> bool:
        """Add the query for *keys* when it is short enough."""
        query = _Query(columns, [conditions[key] for key in keys])
        sql = query.write(events, kept)
        fits = len(sql.encode()) <= most_bytes and query.numbered <= _MOST_NUMBERS
        if fits:
            done.queries.append(Batch(keys, sql))
        return fits

    def split(keys: tuple[str, ...]) -> None:
        if write(keys):
            return
        if len(keys) == 1:
            done.refused[keys[0]] = f"its query is longer than {most_bytes} bytes"
        else:
            middle = len(keys) // 2
            split(keys[:middle])
            split(keys[middle:])

    left = tuple(key for key in conditions if key not in done.refused)
    if not left or write(left):
        return done

    fields = _Fields(columns)
    kinds: dict[bool, list[tuple[bool, str]]] = defaultdict(list)
    for key in left:
        named = all(way.named() for way in fields.plan(conditions[key]))
        has_regex = any(isinstance(test, Regex) for test in _tests(conditions[key]))
        kinds[named].append((has_regex, key))
    for rules in kinds.values():
        split(tuple(key for _, key in sorted(rules, key=lambda rule: rule[0])))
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


def _fault(test: Test, columns: Columns) -> str | None:
    """Return why *test* can't go in a query, which would fail the whole batch with it."""
    for name in (test.field, test.other) if isinstance(test, SameAs) else (test.field,):
        try:
            columns[name]
        except KeyError:
            return f"no column holds {name or 'the text of a whole event'}"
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


def _has_not(node: Node) -> bool:
    match node:
        case Not():
            return True
        case AllOf(children) | AnyOf(children):
            return any(map(_has_not, children))
    return False


class _Fields:
    """The fields one query uses, each read once under a short name."""

    def __init__(self, columns: Columns) -> None:
        self._from = columns
        self.names: dict[str | None, str] = {}
        self._missing: dict[str, str] = {}

    def __getitem__(self, name: str | None) -> Column:
        alias = self.names.setdefault(name, f"__f{len(self.names)}")
        return replace(self._from[name], text=alias, missing=None)

    def read(self) -> list[str]:
        """Return the SQL that reads each field used so far from the source."""
        texts = ((self._from[name].text, alias) for name, alias in self.names.items())
        return [f"{sql} AS {alias}" for sql, alias in (*texts, *self._missing.items())]

    def sql(self, node: Node) -> str:
        """Return *node* in the reference form, over the short names."""
        used: dict[str | None, Column] = {}
        for test in _tests(node):
            used[test.field] = self[test.field]
            if isinstance(test, (Missing, Empty)) and (sql := self._from[test.field].missing):
                alias = self._missing.setdefault(sql, f"__m{len(self._missing)}")
                used[test.field] = replace(used[test.field], missing=alias)
            if isinstance(test, SameAs):
                used[test.other] = self[test.other]
        return write_condition(node, used)

    def plan(self, node: Node) -> list[_Rule]:
        """Return each way *node* can match: the groups it needs and what rules it out."""
        ways = [_Rule(frozenset(), ())]
        for part in node.children if isinstance(node, AllOf) else (node,):
            if isinstance(part, Not):
                inner = part.child
                unless = inner.children if isinstance(inner, AnyOf) else (inner,)
                more = [_Rule(frozenset(), tuple(map(self._term, unless)))]
            elif isinstance(part, AllOf):
                more = self.plan(part)
            elif isinstance(part, AnyOf) and (_ways(part) > _MOST_WAYS or _has_not(part)):
                more = [way for child in part.children for way in self.plan(child)]
            else:
                more = [_Rule(self._term(part), ())]
            if len(ways) * len(more) > _MOST_BRANCHES:
                more = [_Rule(self._whole(part), ())]
            ways = [way.and_(other) for way in ways for other in more]
        return ways

    def _whole(self, node: Node) -> _Term:
        return frozenset({frozenset({_Derived(node)})})

    def _term(self, node: Node) -> _Term:
        if isinstance(node, AllOf):
            return frozenset().union(*map(self._term, node.children))
        if isinstance(node, AnyOf) and _ways(node) <= _MOST_WAYS:
            picks = itertools.product(*map(self._term, node.children))
            return frozenset(frozenset().union(*pick) for pick in picks)
        if isinstance(node, (AnyOf, Not, Constant)):
            return self._whole(node)
        key = self.find(node)
        if isinstance(key, _Scan) and key.confirm:
            return self._whole(node)
        return frozenset({frozenset({key})})

    def find(self, test: Test) -> _Plain | _Scan | _Value | _Check:
        """Return how *test* is found in an event."""
        column = self[test.field]
        if not column.many:
            present = _present(column.text)
            match test:
                case Text():
                    if value := _whole(present, test):
                        return value
                    if plain := _plain(present, test):
                        return plain
                    if pattern := _text_pattern(test):
                        last = [part for part in test.parts if part][-1]
                        ends = last != SpecialChars.WILDCARD_MULTI
                        exact = isinstance(last, str) and not last.endswith("\n")
                        return _Scan(
                            present,
                            pattern,
                            folded=not test.cased,
                            ends=ends and exact,
                            confirm=ends and not exact,
                            holds=max(_texts_of(test), key=len).translate(_SMALL),
                        )
                case Number(_, "=", int(limit)):
                    return _Value(present, str(limit))
                case Regex(_, pattern):
                    if scan := scan_pattern(pattern):
                        return _Scan(
                            present, scan.pattern, confirm=not scan.exact, holds=scan.holds
                        )
            if isinstance(test, Text) and _needs_non_ascii(test):
                return _Check(f"if(isValidASCII({present}), 0, {self.sql(test)})")
        return _Check(self.sql(test))


def _present(text: str) -> str:
    return f"ifNull({text}, '')"


def _small(present: str) -> str:
    """Return a value in small letters, as a text inside a field is compared."""
    return f"lower(replaceAll(replaceAll({present}, '\u017f', 's'), '\u212a', 'k'))"


def _texts_of(test: Text) -> list[str]:
    return [part for part in test.parts if isinstance(part, str)]


def _literal(test: Text) -> str:
    return "".join(_texts_of(test))


def _needs_non_ascii(test: Text) -> bool:
    """Return whether only a value outside ASCII can match, however its letters fold."""
    return not _literal(test).lower().replace("\u017f", "s").isascii()


def _folded(present: str, test: Text) -> str:
    if test.cased:
        return present
    return f"lower({present})" if folds_ascii(_literal(test)) else f"lowerUTF8({present})"


def _whole(present: str, test: Text) -> _Value | None:
    """Return *test* as a lookup when it names a whole value or a whole file name."""
    if name := file_name(test):
        between, value = quote_literal(name[0]), name[1]
        last = f"substringIndex({_folded(present, test)}, {between}, -1)"
        subject = f"if(position({present}, {between}) > 0, {last}, '')"
    elif len(test.parts) == 1 and isinstance(test.parts[0], str) and test.parts[0]:
        subject, value = _folded(present, test), test.parts[0]
    else:
        return None
    return _Value(subject, value if test.cased else value.lower())


def _plain(present: str, test: Text) -> _Plain | None:
    """Return *test* as a plain text to look for, or None when it is more than that."""
    literal = _literal(test)
    if (
        test.cased
        or not folds_ascii(literal)
        or "\0" in literal
        or _COUNT.search(literal)
        or not _LEAST_TEXT <= len(literal.encode()) <= _MOST_STATES
    ):
        return None
    anything = SpecialChars.WILDCARD_MULTI
    match tuple(part for part in test.parts if part):
        case (first, str(text), last) if first == last == anything:
            return _Plain(present, text.translate(_SMALL))
        case (str(text), last) if last == anything:
            return _Plain(present, text.translate(_SMALL), "start")
        case (first, str(text)) if first == anything:
            return _Plain(present, text.translate(_SMALL), "end")
    return None


def _text_pattern(test: Text) -> str | None:
    """Return *test* as a scan pattern, or None where it holds no text to look for."""
    literal = _literal(test)
    # Vectorscan and ClickHouse fold the case of some letters outside ASCII differently.
    if not literal or "\0" in literal or not (test.cased or folds_ascii(literal)):
        return None
    wildcards = sum(not isinstance(part, str) for part in test.parts)
    if len(literal.encode()) + wildcards * _WILDCARD_STATES > _MOST_STATES:
        return None
    parts = [
        _escaped(part if test.cased else part.lower()) if isinstance(part, str) else _WILDCARD[part]
        for part in test.parts
        if part
    ]
    anything = _WILDCARD[SpecialChars.WILDCARD_MULTI]
    head, tail = parts[0] != anything, parts[-1] != anything
    body = "".join(parts[not head : len(parts) - (not tail)])
    # Vectorscan's \z misses hits. Its $ finds them all, and stops before a last newline too.
    return "^" * head + body + "$" * tail


def _escaped(text: str) -> str:
    """Return *text* as a pattern that finds it."""
    return "".join(f"\\{c}" if c in r"\.^$*+?()[]{}|" else c for c in text)


def _commonness(key: _Key) -> float:
    """Return a rough share of events *key* hits, so the rarest groups are tried first."""
    if isinstance(key, (_Plain, _Value)):
        text = key.text if isinstance(key, _Plain) else key.value
        return 0.5 if any(text in often for often in _EVERYDAY) else 2.0 ** -len(text)
    if not isinstance(key, _Scan):
        return 1.0
    return 2.0 ** -len(re.sub(r"\[.*?\]|\\", "", key.pattern))


def _rarity(group: _Group) -> tuple[float, list[str]]:
    return sum(map(_commonness, group)), sorted(map(str, group))


def _texts(texts: Iterable[str]) -> str:
    return f"[{','.join(map(quote_literal, texts))}]::Array(String)"


def _quoted(texts: Iterable[str]) -> str:
    return f"arrayMap(t -> regexpQuoteMeta(t), {_texts(texts)})"


def _array(rows: Iterable[Iterable[int]]) -> str:
    """Return lists of numbers as a typed literal, so an empty list has a type."""
    return f"[{','.join(f'[{",".join(map(str, row))}]' for row in rows)}]::Array(Array(UInt16))"


class _Query:
    """The numbering of one batch's tests, groups and terms."""

    def __init__(self, columns: Columns, conditions: Iterable[Node]) -> None:
        self._fields = fields = _Fields(columns)
        planned = list(map(fields.plan, conditions))
        self._rules = rules = list(itertools.chain(*planned))
        self._owner = [number for number, ways in enumerate(planned, 1) for _ in ways]
        self._tests: dict[_Key, int] = {}
        self._groups: dict[tuple[int, ...], int] = {}
        self._terms: dict[tuple[int, ...], int] = {}
        self._slots = Slots()

        used = dict.fromkeys(
            key
            for rule in rules
            for term in (rule.needs, *rule.unless)
            for group in term
            for key in group
        )
        self._derived = [key for key in used if isinstance(key, _Derived)]
        found = set(itertools.chain(*map(self._asks, used)))
        late = {key for key in found if isinstance(key, _Scan)}
        ways_in = self._ways_in(late)
        found.update(*(keys for keys in ways_in.values() if keys))

        self._plains: dict[tuple[str, bool], list[_Plain]] = defaultdict(list)
        plains = (key for key in found if isinstance(key, _Plain))
        # The texts for how a value starts and ends come last, for _placed to test.
        for key in sorted(plains, key=lambda k: (k.subject, _PLACES.index(k.place), k.text)):
            self._plains[key.subject, key.text.isascii()].append(key)
        self._values: dict[str, list[_Value]] = defaultdict(list)
        values = (key for key in found if isinstance(key, _Value))
        for key in sorted(values, key=lambda k: (k.subject, k.value)):
            self._values[key.subject].append(key)
        self._checks = sorted((k for k in found if isinstance(k, _Check)), key=str)
        self._late: dict[tuple[str, bool], list[_Scan]] = defaultdict(list)
        # The patterns for how a value ends sit side by side, for _late_hits to drop as one range.
        for key in sorted(
            late, key=lambda k: (k.subject, not k.folded, k.ends == k.folded, k.pattern)
        ):
            self._late[key.subject, ways_in[key] is not None].append(key)
        early = itertools.chain(*self._plains.values(), *self._values.values(), self._checks)
        for key in (*early, *itertools.chain(*self._late.values()), *self._derived):
            self._number(key)
        self._gate = {
            scan: sorted({self._tests[way] for key in keys for way in ways_in[key] or ()})
            for scan, keys in self._late.items()
        }

    def _asks(self, key: _Key) -> Iterable[_Key]:
        """Return the tests *key* is worked out from, or itself when it is one."""
        if isinstance(key, _Derived):
            return map(self._fields.find, _tests(key.node))
        return (key,)

    def _ways_in(self, late: Iterable[_Scan]) -> dict[_Scan, _Group | None]:
        """Return tests of which one holds wherever each late pattern can matter, or None."""
        rarest: dict[_Scan, list[_Group | None]] = defaultdict(list)
        for rule in self._rules:
            groups = itertools.chain(*(rule.needs, *rule.unless))
            asked = set(itertools.chain(*map(self._asks, itertools.chain(*groups))))
            known = [g for g in rule.needs if not any(isinstance(k, (_Scan, _Derived)) for k in g)]
            for key in asked:
                if isinstance(key, _Scan):
                    rarest[key].append(min(known, key=_rarity, default=None))
        ways_in: dict[_Scan, _Group | None] = {}
        for key in late:
            ways = []
            if len(key.holds.encode()) >= _LEAST_TEXT and not _COUNT.search(key.holds):
                ways.append(frozenset({_Plain(key.subject, key.holds)}))
            known = [group for group in rarest[key] if group is not None]
            if len(known) == len(rarest[key]):
                ways.append(frozenset().union(*known))
            ways_in[key] = min(ways, key=_rarity, default=None)
        return ways_in

    @property
    def numbered(self) -> int:
        """The highest number in use, once the query is written."""
        return max(map(len, (self._tests, self._groups, self._terms, self._rules)))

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
        if isinstance(key, _Scan) and key.confirm:
            return f"if({seen}, {self._fields.sql(node)}, 0)"
        return seen

    def _hits(self) -> str:
        """Return the array of the tests an event passes, the late and derived ones left out.

        A lookup that finds nothing leaves a 0, which is no test's number.
        """
        lists = []
        for number, ((subject, ascii_only), keys) in enumerate(self._plains.items()):
            found = f"multiMatchAllIndices({_small(subject)}, {self._plain_patterns(keys)})"
            if any(key.place != "anywhere" for key in keys):
                found = _placed(found, f"__s{number}", _small(subject), keys)
            if not ascii_only:
                found = f"if(isValidASCII({subject}), [], {found})"
            lists.append(self._numbers(keys[0], found))
        if self._values:
            lookups = []
            for subject, keys in self._values.items():
                values = _texts(key.value for key in keys)
                numbers = f"[{','.join(str(self._tests[key]) for key in keys)}]::Array(UInt16)"
                lookups.append(f"transform({subject}, {values}, {numbers}, 0::UInt16)")
            lists.append(f"[{', '.join(lookups)}]")
        if self._checks:
            lists.append(_passed((key.sql, self._tests[key]) for key in self._checks))
        return f"arrayConcat({', '.join(lists)})" if lists else "[]::Array(UInt16)"

    def _late_hits(self) -> str:
        """Return ``hits`` with the late patterns an event holds."""
        lists = ["hits"]
        for (subject, gated), keys in self._late.items():
            found = f"multiMatchAllIndices({subject}, {self._late_patterns(keys)})"
            if ends := [number for number, key in enumerate(keys, 1) if key.ends]:
                others = f"arrayFilter(i -> i < {ends[0]} OR i > {ends[-1]}, {found})"
                found = f"if(endsWith({subject}, '\\n'), {others}, {found})"
            if gated:
                gate = ", ".join(map(str, self._gate[subject, gated]))
                found = f"if(arrayExists(x -> x IN ({gate}), hits), {found}, [])"
            lists.append(self._numbers(keys[0], found))
        return f"arrayConcat({', '.join(lists)})"

    def _plain_patterns(self, keys: Sequence[_Plain]) -> str:
        """Return the SQL of the patterns that find plain texts, in a cache slot of their own."""
        texts = [key.text for key in keys]
        if salt := self._slots.salt([quote_meta(text) for text in texts]):
            last = f"concat({quote_literal(salt)}, regexpQuoteMeta({quote_literal(texts[-1])}))"
            return f"arrayPushBack({_quoted(texts[:-1])}, {last})"
        return _quoted(texts)

    def _late_patterns(self, keys: Sequence[_Scan]) -> str:
        """Return the SQL of one late scan's patterns, the folded first, in a slot of their own."""
        folded = [key.pattern for key in keys if key.folded]
        written = [key.pattern for key in keys if not key.folded]
        read = [*(f"(?i){pattern}" for pattern in folded), *written]
        if salt := self._slots.salt(read):
            # The salted pattern is written whole, the last as the server reads them.
            if not written:
                folded.pop()
            written[-1:] = [salt + read[-1]]
        patterns = f"arrayMap(p -> concat('(?i)', p), {_texts(folded)})"
        return f"arrayConcat({patterns}, {_texts(written)})"

    def _numbers(self, first: _Key, found: str) -> str:
        """Return the places a scan *found* as test numbers, *first* being at place 1."""
        return f"arrayMap(i -> toUInt16(i + {self._tests[first] - 1}), {found})"

    def _gates(self) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
        """Return the rules each test is a way in to, by their two rarest groups."""
        first: dict[int, list[int]] = defaultdict(list)
        second: dict[int, list[int]] = defaultdict(list)
        for number, rule in enumerate(self._rules, 1):
            groups = sorted(rule.needs, key=_rarity)
            if not groups:
                continue
            for gate, group in ((first, groups[0]), (second, groups[1 % len(groups)])):
                for key in group:
                    gate[self._tests[key]].append(number)
        return first, second

    def _names(self) -> str:
        """Return a test that drops the events no rule can match by name, or nothing."""
        wanted: dict[str, set[str]] = defaultdict(set)
        for rule in self._rules:
            named = rule.named()
            if named is None:
                return ""
            for key in named:
                if isinstance(key, _Value):
                    wanted[key.subject].add(key.value)
        return " OR ".join(
            f"{subject} IN ({', '.join(map(quote_literal, sorted(values)))})"
            for subject, values in wanted.items()
        )

    def write(self, events: str, keep: Sequence[str]) -> str:
        """Return the query over *events*."""
        needs = _array(sorted(map(self._group, rule.needs)) for rule in self._rules)
        # One group is enough to rule most rules out, so only the rest need a step of their own.
        barred = _array(
            sorted(self._group(group) for term in rule.unless if len(term) == 1 for group in term)
            for rule in self._rules
        )
        unless = _array(
            sorted(self._term(term) for term in rule.unless if len(term) != 1)
            for rule in self._rules
        )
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
            if isinstance(scan := self._fields.find(test), _Scan) and scan.confirm
        }
        scanned = {subject for subject, _ in self._late}
        late = {name for name in self._fields.names.values() if _present(name) in scanned}
        maybe = f"arrayIntersect({', '.join(map(by_test, self._gates()))})"
        if always := [number for number, rule in enumerate(self._rules, 1) if not rule.needs]:
            maybe = f"arrayConcat({maybe}, {always}::Array(UInt16))"
        groups = f"arrayDistinct({by_test(groups_of, 'if(empty(maybe), [], hits)')})"
        ruled_out = f"arrayDistinct(arrayFlatten(arrayMap(r -> {unless}[r], held)))"

        names = self._names()
        sql = _select((*keep, *self._fields.read()), f"{events} WHERE {names}" if names else events)
        sql = _select((*keep, *sorted(confirmed | late), f"{self._hits()} AS hits"), f"({sql})")
        if late:
            sql = _select((*keep, *sorted(confirmed), f"{self._late_hits()} AS hits"), f"({sql})")
        if self._derived:
            sql = _select((*keep, f"arrayConcat(hits, {derived}) AS hits"), f"({sql})")
        sql = _select((*keep, "hits", f"{maybe} AS maybe"), f"({sql})")
        sql = _select((*keep, "maybe", f"{groups} AS groups"), f"({sql})")
        held = f"hasAll(groups, {needs}[r])"
        if any(len(term) == 1 for rule in self._rules for term in rule.unless):
            held = f"{held} AND NOT hasAny(groups, {barred}[r])"
        held = f"arrayFilter(r -> {held}, maybe)"
        sql = _select((*keep, "groups", f"{held} AS held"), f"({sql})")
        fired = "held"
        if self._terms:
            cut = f"arrayFilter(x -> hasAll(groups, {terms}[x]), {ruled_out})"
            sql = _select((*keep, "held", f"{cut} AS cut"), f"({sql})")
            fired = f"arrayFilter(r -> NOT hasAny(cut, {unless}[r]), held)"
        if len(set(self._owner)) < len(self._owner):
            fired = f"arrayDistinct(arrayMap(r -> {self._owner}::Array(UInt16)[r], {fired}))"
        return _select((f"arrayJoin({fired}) AS rule", *keep), f"({sql})")


def _placed(scan: str, name: str, value: str, keys: Sequence[_Plain]) -> str:
    """Return the places *scan* found, a text for a start or an end tested to be there.

    Args:
        scan: The scan for *keys*, whose starts and then ends come last.
        name: A name for its result.
        value: The value it scans.
        keys: The texts.
    """
    edges = [key for key in keys if key.place != "anywhere"]
    inside = len(keys) - len(edges)
    starts = inside + sum(key.place == "start" for key in edges)
    size = max(len(key.text.encode()) for key in edges)
    text = f"{_texts(key.text for key in edges)}[i - {inside}]"
    # A whole value would be copied once a text found.
    first, last = f"left({value}, {size})", f"right({value}, {size})"
    there = f"if(i <= {starts}, startsWith({first}, {text}), endsWith({last}, {text}))"
    return (
        f"arrayConcat(arrayFilter(i -> i <= {inside}, ({scan} AS {name})),"
        f" arrayFilter(i -> {there}, arrayFilter(i -> i > {inside}, {name})))"
    )


def _select(columns: Iterable[str], source: str) -> str:
    return f"SELECT {', '.join(columns)} FROM {source}"  # noqa: S608


def _passed(tests: Iterable[tuple[str, int]]) -> str:
    """Return the numbers of the tests that hold, each given with its SQL."""
    return f"arrayFilter(x -> x > 0, [{', '.join(f'if({t}, {n}, 0)::UInt16' for t, n in tests)}])"
