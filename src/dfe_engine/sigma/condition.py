#  Project:      dfe-engine
#  File:         sigma/condition.py
#  Purpose:      A Sigma rule's condition as typed tests, before any SQL is written
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Turn a Sigma rule into a tree of typed tests.

pySigma parses the rule and applies its field-mapping pipeline. :class:`TreeBackend`
then takes each test with its value still typed, so nothing here ever unpicks SQL text.
Every test is either true or false on every event: a missing field fails its test, and
so passes one under ``not``. A test for absence or for an empty value is the exception,
which a missing field passes.
"""

import re
from collections.abc import Container, Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, ClassVar, Literal

from sigma.collection import SigmaCollection
from sigma.conditions import (
    ConditionAND,
    ConditionFieldEqualsValueExpression,
    ConditionNOT,
    ConditionOR,
    ConditionValueExpression,
)
from sigma.conversion.base import TextQueryBackend
from sigma.conversion.state import ConversionState
from sigma.correlations import SigmaCorrelationRule
from sigma.exceptions import SigmaFeatureNotSupportedByBackendError, SigmaPlaceholderError
from sigma.processing.pipeline import ProcessingPipeline
from sigma.rule import SigmaDetection, SigmaDetections, SigmaRule
from sigma.types import (
    CompareOperators,
    SigmaBool,
    SigmaCasedString,
    SigmaCIDRExpression,
    SigmaCompareExpression,
    SigmaExists,
    SigmaExpansion,
    SigmaFieldReference,
    SigmaNull,
    SigmaNumber,
    SigmaRegularExpression,
    SigmaRegularExpressionFlag,
    SigmaString,
    SigmaTimestampPart,
    SigmaType,
    SpecialChars,
)

from dfe_engine.feeds.types import MAX_NODES
from dfe_engine.sigma.nodes import (
    ANY,
    ONE,
    AllOf,
    AnyOf,
    Constant,
    Empty,
    Missing,
    Network,
    Node,
    Not,
    Number,
    Part,
    Place,
    Regex,
    SameAs,
    Text,
    Truth,
)

_WILDCARDS = {SpecialChars.WILDCARD_MULTI: ANY, SpecialChars.WILDCARD_SINGLE: ONE}
_OPERATORS: Mapping[CompareOperators, Literal["!=", "<", "<=", ">", ">="]] = {
    CompareOperators.LT: "<",
    CompareOperators.LTE: "<=",
    CompareOperators.GT: ">",
    CompareOperators.GTE: ">=",
    CompareOperators.NEQ: "!=",
}


def _unsupported(what: str) -> SigmaFeatureNotSupportedByBackendError:
    return SigmaFeatureNotSupportedByBackendError(f"{what} can't run as a hunt condition")


def _parts(value: SigmaString) -> tuple[Part, ...]:
    if value.contains_placeholder():
        raise SigmaPlaceholderError(f"'{value}' holds a placeholder nothing has filled in")
    return tuple(
        part if isinstance(part, str) else _WILDCARDS[part]
        for part in value.s
        if isinstance(part, (str, SpecialChars))
    )


def _pattern(value: SigmaRegularExpression) -> str:
    """Return the pattern with its flags, ``.`` not matching a line break unless asked."""
    if value.regexp.contains_placeholder():
        raise SigmaPlaceholderError(f"'{value.regexp}' holds a placeholder nothing has filled in")
    on = "".join(sorted(value.sigma_to_re_flag[flag] for flag in value.flags))
    off = "" if SigmaRegularExpressionFlag.DOTALL in value.flags else "-s"
    return f"(?{on}{off}){value.regexp}"


def _place(value: SigmaFieldReference) -> Place:
    if value.starts_with and value.ends_with:
        return "anywhere"
    if value.starts_with:
        return "start"
    return "end" if value.ends_with else "whole"


def is_empty_value(value: SigmaType) -> bool:
    """Return whether a rule's value is the empty string."""
    return isinstance(value, SigmaString) and all(part == "" for part in value.s)


def _field_test(name: str, value: SigmaType) -> Node:
    """Return the test of field *name* against a rule's value."""
    match value:
        case SigmaString() if is_empty_value(value):
            return Empty(name)
        case SigmaString():
            return Text(name, _parts(value), cased=isinstance(value, SigmaCasedString))
        case SigmaTimestampPart():
            raise _unsupported(f"A time part of '{name}'")
        case SigmaNumber():
            return Number(name, "=", value.number)
        case SigmaBool():
            return Truth(name, bool(value))
        case SigmaRegularExpression():
            return Regex(name, _pattern(value))
        case SigmaCIDRExpression():
            return Network(name, value.network[0], value.network[-1])
        case SigmaCompareExpression(number=SigmaTimestampPart()):
            raise _unsupported(f"A time part of '{name}'")
        case SigmaCompareExpression():
            return Number(name, _OPERATORS[value.op], value.number.number)
        case SigmaFieldReference():
            return SameAs(name, value.field, _place(value), cased=value.cased)
        case SigmaNull():
            return Missing(name)
        case SigmaExists():
            return Not(Missing(name)) if value.exists else Missing(name)
        case SigmaExpansion():
            return AnyOf(tuple(_field_test(name, item) for item in value.values))
    raise _unsupported(f"{type(value).__name__} on '{name}'")


def _keyword_test(value: SigmaType) -> Node:
    """Return the test for a keyword, found anywhere in the event's text."""
    match value:
        case SigmaString():
            return Text(None, (ANY, *_parts(value), ANY))
        case SigmaNumber():
            return Text(None, (ANY, str(value.number), ANY))
        case SigmaRegularExpression():
            return Regex(None, _pattern(value))
        case SigmaExpansion():
            return AnyOf(tuple(_keyword_test(item) for item in value.values))
    raise _unsupported(f"{type(value).__name__} as a keyword")


class TreeBackend(TextQueryBackend):
    """The pySigma backend whose output is a :data:`Node`, one per rule condition.

    pySigma sends every node of a rule through :meth:`convert_condition`, so none of the
    base class's text building runs.
    """

    name: ClassVar[str] = "DFE condition tree"
    formats: ClassVar[dict[str, str]] = {"default": "Condition tree"}
    correlation_methods: ClassVar[dict[str, str] | None] = None

    def convert_condition(self, cond: Any, state: ConversionState) -> Any:
        """Return the condition as a tree, or None where a pipeline dropped all of it."""
        match cond:
            case None:
                return None
            case ConditionFieldEqualsValueExpression():
                return _field_test(cond.field, cond.value)
            case ConditionValueExpression():
                return _keyword_test(cond.value)
            case ConditionOR() | ConditionAND() | ConditionNOT():
                converted = (self.convert_condition(arg, state) for arg in cond.args)
                children = tuple(node for node in converted if node is not None)
                if not children:
                    return None
                if isinstance(cond, ConditionNOT):
                    return Not(children[0])
                return AllOf(children) if isinstance(cond, ConditionAND) else AnyOf(children)
        raise _unsupported(type(cond).__name__)

    def finish_query(
        self, rule: SigmaRule | SigmaCorrelationRule, query: Any, state: ConversionState
    ) -> Any:
        """Return the tree, with no deferred text to add."""
        return query

    def finalize_query_default(
        self,
        rule: SigmaRule | SigmaCorrelationRule,
        query: Any,
        index: int,
        state: ConversionState,
    ) -> Any:
        """Return the tree as it is."""
        return query


def _tests_in(detection: SigmaDetection) -> int:
    """How many values a selection tests."""
    count, pending = 0, list(detection.detection_items)
    while pending:
        item = pending.pop()
        if isinstance(item, SigmaDetection):
            pending.extend(item.detection_items)
            continue
        for value in item.value:
            count += len(value.values) if isinstance(value, SigmaExpansion) else 1
    return count


def _refuse_repeated(detection: SigmaDetections) -> None:
    """Refuse conditions that test too many values, each time one names a selection counted."""
    sizes = {name: _tests_in(held) for name, held in detection.detections.items()}
    total = 0
    for word in re.findall(r"[^\s()|]+", " ".join(detection.condition)):
        if word in sizes:
            total += sizes[word]
        elif word == "them" or "*" in word:
            total += sum(
                size for name, size in sizes.items() if word == "them" or fnmatchcase(name, word)
            )
        if total > MAX_NODES:
            raise _unsupported(f"A condition of over {MAX_NODES} tests")


def rule_condition(rule: SigmaRule, pipeline: ProcessingPipeline | None = None) -> Node:
    """Return what *rule* tests, its fields renamed by *pipeline*.

    Args:
        rule: The parsed rule, which the pipeline changes in place.
        pipeline: The mapping to a naming standard, or None to keep Sigma's names.

    Returns:
        The condition. A rule with several is true when any of them is.

    Raises:
        SigmaError: If the rule holds something no hunt condition can say.
    """
    # pySigma writes a selection out again for every time the condition names it.
    _refuse_repeated(rule.detection)
    trees = TreeBackend(pipeline).convert(SigmaCollection([rule]))
    if not trees:
        raise _unsupported("A rule with no test")
    return trees[0] if len(trees) == 1 else AnyOf(tuple(trees))


@dataclass(slots=True)
class Bound:
    """A condition cut down to the fields a source has.

    Attributes:
        condition: The condition, holding no field the source lacks.
        missing: The fields the rule tests and the source lacks.
        widened: Those of them without which the rule matches more than it says.
    """

    condition: Node
    missing: set[str] = field(default_factory=set)
    widened: set[str] = field(default_factory=set)


def bind(condition: Node, fields: Container[str | None]) -> Bound:
    """Settle every test on a field the source doesn't have.

    Args:
        condition: The rule's condition.
        fields: The fields the source has, with None among them when the source keeps
            the whole event's text.

    Returns:
        The condition that is left, and the fields that were missing.
    """
    missing: set[str] = set()
    left, widened = _bind(condition, fields, missing)
    return Bound(left, missing, widened)


def _bind(
    node: Node, fields: Container[str | None], missing: set[str], *, negated: bool = False
) -> tuple[Node, set[str]]:
    match node:
        case Constant():
            return node, set()
        case Not(child):
            inner, widened = _bind(child, fields, missing, negated=not negated)
            left = Constant(not inner.value) if isinstance(inner, Constant) else Not(inner)
            return left, widened
        case AllOf(children) | AnyOf(children):
            settled = [_bind(child, fields, missing, negated=negated) for child in children]
            return _bind_group(node, settled)
    tested = {node.field, node.other} if isinstance(node, SameAs) else {node.field}
    absent = [name for name in tested if name not in fields]
    if not absent:
        return node, set()
    named = {name or "the event's text" for name in absent}
    missing |= named
    passes = isinstance(node, Missing)
    return Constant(passes), named if passes != negated else set()


def _bind_group(
    group: AllOf | AnyOf, children: list[tuple[Node, set[str]]]
) -> tuple[Node, set[str]]:
    settles = Constant(isinstance(group, AnyOf))
    if settling := [widened for child, widened in children if child == settles]:
        # One child settles the group, so only its fields count.
        return settles, min(settling, key=len)
    widened = set().union(*(widened for _, widened in children))
    kept = tuple(child for child, _ in children if not isinstance(child, Constant))
    if not kept:
        return Constant(not settles.value), widened
    return (kept[0] if len(kept) == 1 else type(group)(kept)), widened
