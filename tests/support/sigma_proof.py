#  Project:      dfe-engine
#  File:         tests/support/sigma_proof.py
#  Purpose:      Prove compiled Sigma SQL against pySigma's own rule matcher
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Events made from a Sigma rule, judged by pySigma and by compiled SQL on ClickHouse.

Each way a rule can match gives an event, and each test in it is then broken by itself,
which gives the near misses. A field tested under ``not`` is also left out and left
empty. The events need no care to be right: pySigma's matcher decides what every one
of them should do. The one difference is ours: a test for an empty value also matches a
missing field, so the matcher judges a copy of the rule that says so.
"""

import copy
import functools
import itertools
import json
import re
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from typing import Any

from hypothesis import HealthCheck, find, settings
from hypothesis import strategies as st
from hypothesis.errors import HypothesisException
from sigma.conditions import ConditionAND, ConditionNOT, ConditionOR
from sigma.matching import Event, EventLogSource, SigmaRuleMatcher
from sigma.matching.compiler import MatchCompiler
from sigma.rule import SigmaDetection, SigmaRule
from sigma.types import (
    CompareOperators,
    SigmaBool,
    SigmaCIDRExpression,
    SigmaCompareExpression,
    SigmaExists,
    SigmaExpansion,
    SigmaFieldReference,
    SigmaNull,
    SigmaNumber,
    SigmaRegularExpression,
    SigmaString,
    SpecialChars,
)

from dfe_engine.clickhouse.quoting import quote_identifier, quote_literal
from dfe_engine.sigma.condition import is_empty_value

NEUTRAL = "zzz"
RAW = "_raw"
"""The column holding a whole event's text, which a keyword test searches."""

_LOADED = -1
_TIME = datetime(2026, 1, 1, tzinfo=UTC)
_LOGSOURCE = EventLogSource()
_JUDGE = MatchCompiler()

type Leaf = tuple[Any, bool]
"""One test of a rule, and whether the event should pass it."""


type Query = tuple[Sequence[int], str]
"""The rules a query answers, and SQL giving (rule counted from 1, _rule, _case) a hit."""


@dataclass(frozen=True, slots=True)
class Case:
    """One made event and pySigma's verdict on it.

    Attributes:
        kind: How the event was made, for the report.
        event: The event, keyed by the rule's field names.
        matches: Whether the rule matches it.
    """

    kind: str
    event: dict[str, Any]
    matches: bool


@dataclass(slots=True)
class Score:
    """What compiled SQL got wrong on one rule's cases.

    Attributes:
        missed: Cases the rule matches and the SQL doesn't.
        false: Cases the SQL matches and the rule doesn't.
        error: Why the rule has no SQL result, or why its result can't be right.
        exercised: Whether any case matches the rule at all.
    """

    missed: list[Case] = field(default_factory=list)
    false: list[Case] = field(default_factory=list)
    error: str | None = None
    exercised: bool = False


def _ways(node: Any, passes: bool) -> list[list[Leaf]]:
    """List the leaf tests to pass or fail for *node* to come out as *passes*."""
    if isinstance(node, ConditionNOT):
        return _ways(node.args[0], not passes)
    if isinstance(node, (ConditionAND, ConditionOR)):
        children = [_ways(arg, passes) for arg in node.args]
        if isinstance(node, ConditionAND) != passes:
            return list(itertools.chain.from_iterable(children))
        count = max(len(ways) for ways in children)
        return [[leaf for ways in children for leaf in ways[i % len(ways)]] for i in range(count)]
    name, value = getattr(node, "field", None), node.value
    if isinstance(value, SigmaExpansion) and passes:
        return [[((name, item), True)] for item in value.values]
    return [[((name, value), passes)]]


@functools.cache
def _regex_text(pattern: str) -> str:
    """Return the simplest text the regular expression finds."""
    try:
        return find(
            st.from_regex(re.compile(pattern, re.ASCII), alphabet=st.characters(codec="ascii")),
            lambda _: True,
            settings=settings(
                max_examples=20, database=None, suppress_health_check=list(HealthCheck)
            ),
            random=Random(0),
        )
    except HypothesisException, re.error, ValueError, NotImplementedError:
        return NEUTRAL


def _text(patterns: Sequence[SigmaString], inside: Sequence[str] = ()) -> str:
    """Return one text that fits every pattern, where their ends agree.

    It also holds each text of *inside*, unless a pattern has no room for more.
    """
    head, middle, tail = "", list(inside), ""
    for pattern in patterns:
        if not pattern.contains_special():
            return pattern.to_plain_regex()
        parts = ["q" if p == SpecialChars.WILDCARD_SINGLE else p for p in pattern.s]
        runs = [
            "".join(str(part) for part in run)
            for is_text, run in itertools.groupby(parts, lambda p: isinstance(p, str))
            if is_text
        ]
        if runs and isinstance(parts[0], str):
            head = max(head, runs.pop(0), key=len)
        if runs and isinstance(parts[-1], str):
            tail = max(tail, runs.pop(), key=len)
        middle += runs
    return head + " ".join(middle) + tail


def _number(test: SigmaCompareExpression, *, passes: bool) -> int | float:
    """Return a number on the side of the comparison that passes it, or fails it."""
    limit = test.number.number
    if test.op == CompareOperators.NEQ:
        return limit + 1 if passes else limit
    below = test.op in (CompareOperators.LT, CompareOperators.LTE)
    return limit - 1 if below == passes else limit + 1


def _whole_event(tests: Sequence[Any]) -> str:
    """Return an event's text holding every keyword."""
    found = (
        _regex_text(str(t.regexp)) if isinstance(t, SigmaRegularExpression) else _text([t])
        for t in tests
        if isinstance(t, (SigmaRegularExpression, SigmaString))
    )
    return " ".join(found) or NEUTRAL


def _value(tests: Sequence[Any]) -> Any:
    """Return a value that passes every test, or None to leave the field out."""
    strings = [t for t in tests if isinstance(t, SigmaString)]
    if strings:
        found = [_regex_text(str(t.regexp)) for t in tests if isinstance(t, SigmaRegularExpression)]
        return _text(strings, found)
    test = tests[0]
    if isinstance(test, SigmaNull):
        return None
    if isinstance(test, SigmaExists):
        return NEUTRAL if test.exists else None
    if isinstance(test, SigmaBool):
        return bool(test)
    if isinstance(test, SigmaCompareExpression):
        return _number(test, passes=True)
    if isinstance(test, SigmaNumber):
        return test.number
    if isinstance(test, SigmaCIDRExpression):
        return str(test.network[-1])
    if isinstance(test, SigmaRegularExpression):
        return _regex_text(str(test.regexp))
    return NEUTRAL


def _event(leaves: Iterable[Leaf], *, untested: Any = NEUTRAL) -> dict[str, Any]:
    """Return an event passing the leaves marked to pass.

    A field no leaf wants passed takes *untested*, and None leaves it out.
    """
    passing: dict[str, list[Any]] = {}
    failing: dict[str, Any] = {}
    for (name, value), passes in leaves:
        name = RAW if name is None else name
        passing.setdefault(name, [])
        if passes:
            passing[name].append(value)
        elif isinstance(value, SigmaCompareExpression) and untested is not None:
            failing[name] = _number(value, passes=False)
    event = {}
    for name, tests in passing.items():
        if tests:
            event[name] = _whole_event(tests) if name == RAW else _value(tests)
        else:
            event[name] = failing.get(name, untested)
    for name, tests in passing.items():
        for test in tests:
            if isinstance(test, SigmaFieldReference):
                event[name] = event.setdefault(test.field, NEUTRAL)
    return {name: value for name, value in event.items() if value is not None}


def _variants(event: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield the event with one field changed: gone, empty, other case or longer."""
    for name, value in event.items():
        yield "field missing", {k: v for k, v in event.items() if k != name}
        if isinstance(value, str):
            yield "field empty", {**event, name: ""}
            yield "other case", {**event, name: value.swapcase()}
            yield "text before", {**event, name: f"x{value}"}
            yield "text after", {**event, name: f"{value}x"}


def _made(rule: SigmaRule) -> Iterator[tuple[str, dict[str, Any]]]:
    broken_already: set[tuple[int, bool]] = set()
    for condition in rule.detection.parsed_condition:
        for number, way in enumerate(_ways(condition.parsed, passes=True)):
            event = _event(way)
            yield "match", event
            yield "unwanted fields missing", _event(way, untested=None)
            yield "unwanted fields empty", _event(way, untested="")
            for i, (leaf, passes) in enumerate(way):
                if (id(leaf[1]), passes) in broken_already:
                    continue
                broken_already.add((id(leaf[1]), passes))
                broken = [*way[:i], (leaf, not passes), *way[i + 1 :]]
                yield "one test broken", _event(broken)
            if number < 3:
                yield from _variants(event)


def _ruled(rule: SigmaRule) -> SigmaRule:
    """Return a copy of the rule in which an empty value also matches a missing field."""
    ruled = copy.deepcopy(rule)
    pending: list[Any] = list(ruled.detection.detections.values())
    while pending:
        item = pending.pop()
        if isinstance(item, SigmaDetection):
            pending.extend(item.detection_items)
        elif item.field is not None and any(map(is_empty_value, item.value)):
            item.value = [*item.value, SigmaNull()]
    return ruled


def cases(rule: SigmaRule) -> list[Case]:
    """Make the rule's events and have pySigma judge each one.

    Args:
        rule: The rule, before any field mapping.

    Returns:
        The distinct events, each with its verdict.
    """
    matcher = SigmaRuleMatcher(_ruled(rule), _JUDGE)
    seen: set[str] = set()
    found = []
    for kind, event in _made(rule):
        key = json.dumps(event, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        judged = Event(_TIME, _LOGSOURCE, event, raw=event.get(RAW, ""))
        verdict = matcher.matches(judged) is not None
        found.append(Case(kind, event, verdict))
    return found


def _column_text(value: Any) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _load(judged: Sequence[Sequence[Case]], names: Sequence[str]) -> Iterator[str]:
    """Yield the statements that load every case into one ``events`` view."""
    column = {name: f"f{i}" for i, name in enumerate(names)}
    declared = "rule UInt32, case UInt32" + "".join(
        f", {c} Nullable(String)" for c in column.values()
    )
    renamed = "".join(f", {c} AS {quote_identifier(name)}" for name, c in column.items())
    rows = (
        json.dumps(
            {"rule": r, "case": c}
            | {column[name]: _column_text(value) for name, value in case.event.items()}
        )
        for r, rule in enumerate(judged)
        for c, case in enumerate(rule)
    )
    yield f"CREATE TABLE made ({declared}) ENGINE = MergeTree ORDER BY (rule, case)"
    yield "SET max_query_size = 0"
    for batch in itertools.batched(rows, 5000, strict=False):
        data = quote_literal("\n".join(batch))
        yield f"INSERT INTO made SELECT * FROM format(JSONEachRow, '{declared}', {data})"
    yield "SET max_query_size = DEFAULT"
    yield f"CREATE VIEW events AS SELECT rule AS _rule, case AS _case{renamed} FROM made"
    yield f"SELECT {_LOADED}, [toUInt32(count())] FROM events"


def one_query_each(conditions: Sequence[str | None]) -> list[Query]:
    """Return a query a rule from each rule's WHERE condition, None where none compiled."""
    return [
        ([r], f"SELECT 1 AS rule, _rule, _case FROM events WHERE _rule = {r} AND ({condition})")
        for r, condition in enumerate(conditions)
        if condition is not None
    ]


def score(
    judged: Sequence[Sequence[Case]],
    queries: Sequence[Query],
    clickhouse: Sequence[str],
    store: Path,
) -> list[Score]:
    """Run the queries and compare what each rule finds in its own cases with the verdicts.

    Args:
        judged: The cases, one list a rule.
        queries: The compiled rules, a rule in at most one. They read the ``events`` view.
        clickhouse: The argv prefix that runs clickhouse-local.
        store: A folder for ClickHouse's files that no other run uses.

    Returns:
        One score a rule, in the same order.

    Raises:
        RuntimeError: If ClickHouse didn't load every event.
    """
    names = sorted({name for rule in judged for case in rule for name in case.event})
    script = [
        *_load(judged, names),
        *(
            # A number past the end of a ClickHouse array reads 0, which is a rule here.
            f"SELECT {n}, groupArrayIf((_rule, _case), {list(rules)}[rule] = _rule),"
            f" countIf(rule NOT BETWEEN 1 AND {len(rules)}) FROM ({sql})"
            for n, (rules, sql) in enumerate(queries)
        ),
    ]
    done = subprocess.run(
        [*clickhouse, "--ignore-error", "--format=JSONCompactEachRow", f"--path={store}"],
        input=";\n".join(script) + ";\n",
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    lines = map(json.loads, done.stdout.splitlines())
    # A server setting may quote the 64-bit count, so "0" is read as a number.
    answers = {n: found for n, found, *unknown in lines if not any(map(int, unknown))}
    if answers.pop(_LOADED, None) != [sum(map(len, judged))]:
        raise RuntimeError(f"clickhouse-local didn't load the events: {done.stderr[:2000]}")
    compiled = {r for rules, _ in queries for r in rules}
    hits: dict[int, Counter[int]] = {r: Counter() for n in answers for r in queries[n][0]}
    for rule, case in itertools.chain.from_iterable(answers.values()):
        hits[rule][case] += 1
    return [_compare(rule, hits.get(r), compiled=r in compiled) for r, rule in enumerate(judged)]


def _compare(rule: Sequence[Case], hits: Counter[int] | None, *, compiled: bool) -> Score:
    result = Score(exercised=any(case.matches for case in rule))
    if hits is None:
        result.error = "the query failed" if compiled else "no SQL compiled"
        return result
    for number, case in enumerate(rule):
        if case.matches and number not in hits:
            result.missed.append(case)
        elif hits[number] > case.matches:
            result.false.append(case)
    if any(number not in range(len(rule)) for number in hits):
        result.error = "the query found a case the rule doesn't have"
    return result
