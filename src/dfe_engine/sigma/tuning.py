#  Project:      dfe-engine
#  File:         sigma/tuning.py
#  Purpose:      Read a Sigma Filter, the form a rule tuning takes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Read a Sigma Filter as the Sigma specification and pySigma define it."""

import uuid
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from sigma.exceptions import SigmaError
from sigma.filters import SigmaFilter
from sigma.rule import SigmaDetections, SigmaLogSource, SigmaRule

from dfe_engine.feeds.types import MAX_NESTING, Item
from dfe_engine.hunts.rule_condition import MAX_WHERE_BYTES
from dfe_engine.sigma.condition import rule_condition
from dfe_engine.sigma.nodes import AllOf, AnyOf, Node, Not, Text

_LOG_SOURCE = ("product", "category", "service")


@dataclass(frozen=True, slots=True)
class HeldFilter:
    """A Sigma Filter as parsed, which no caller may change.

    Attributes:
        parsed: The filter.
        labels: What its log source says a rule's labels must be.
        rules: The ids, names and titles of the rules it names, or None for any.
    """

    parsed: SigmaFilter
    labels: Mapping[str, str]
    rules: frozenset[str] | None

    def touches(self, item: Item) -> bool:
        """Return whether the filter's log source and rules take in *item*."""
        if any(item.labels.get(label) != wanted for label, wanted in self.labels.items()):
            return False
        said = (item.id, item.title, item.labels.get("name"))
        return self.rules is None or not self.rules.isdisjoint(said)


def rule_id(value: Any) -> str:
    """Return a rule's id in the one spelling of a UUID, so two spellings of it are one rule."""
    text = str(value or "")
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def as_rule(held: SigmaFilter, log_source: SigmaLogSource) -> SigmaRule:
    """Return a rule of *log_source* that matches what *held* lets through."""
    # A field renaming changes the detections it is given in place.
    detection = SigmaDetections(deepcopy(held.filter.detections), held.filter.condition)
    return SigmaRule(title=held.title, logsource=log_source, detection=detection)


def _refuse_vast(condition: Node) -> None:
    """Refuse a condition that nests past what a file may, or can't fit in a hunt."""
    size, stack = 0, [(condition, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_NESTING:
            raise ValueError(f"filter.condition nests deeper than {MAX_NESTING}")
        match node:
            case AllOf(children) | AnyOf(children):
                stack.extend((child, depth + 1) for child in children)
            case Not(child):
                stack.append((child, depth + 1))
            case Text(parts=parts):
                size += sum(len(part) for part in parts if isinstance(part, str))
        # A selection the condition names often is written out each time.
        if size > MAX_WHERE_BYTES:
            raise ValueError(f"filter.condition tests over {MAX_WHERE_BYTES} characters")


def read_filter(doc: Mapping[str, Any]) -> HeldFilter:
    """Return the Sigma Filter that *doc* holds.

    Raises:
        ValueError: It isn't one, or tests something no hunt condition can say.
    """
    said = {label: doc["logsource"].get(label) for label in _LOG_SOURCE}
    labels = {label: value for label, value in said.items() if value is not None}
    if not labels or not all(isinstance(v, str) and v.strip() for v in labels.values()):
        raise ValueError("logsource must name a product, a category or a service")
    rules = doc["filter"].get("rules")
    if rules == []:
        raise ValueError("filter.rules is empty, so name a rule or say any")
    listed = rules if isinstance(rules, list) else [rules]
    if not all(isinstance(rule, str) and rule.strip() for rule in listed):
        raise ValueError("filter.rules must be any, or rule ids, names or titles as text")
    try:
        parsed = SigmaFilter.from_dict(dict(doc))
        # A condition that can't be read shows up only when it is worked out.
        condition = rule_condition(as_rule(parsed, parsed.logsource))
    except RecursionError as exc:
        raise ValueError(f"filter.condition nests deeper than {MAX_NESTING}") from exc
    except (SigmaError, TypeError, AttributeError, KeyError) as exc:
        raise ValueError(f"not a Sigma Filter: {exc}") from exc
    _refuse_vast(condition)
    return HeldFilter(
        parsed,
        {label: value.strip().lower() for label, value in labels.items()},
        None
        if isinstance(parsed.filter.rules, str)
        else frozenset(listed) | {rule_id(rule) for rule in listed},
    )
