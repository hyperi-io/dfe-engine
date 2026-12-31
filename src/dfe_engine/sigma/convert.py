#  Project:      dfe-engine
#  File:         sigma/convert.py
#  Purpose:      Write one Sigma rule as the conditions that read a source's table
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Bind a Sigma rule to a source's fields, and write it as the runner and a person read it."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sigma.filters import SigmaFilter
from sigma.rule import SigmaRule

from dfe_engine.hunts.rule_condition import MAX_WHERE_BYTES, refuse_labels
from dfe_engine.hunts.rule_guard import refuse_rule_condition
from dfe_engine.hunts.rule_rewriter import strip_time_placeholder
from dfe_engine.sigma.bound_condition import to_yaml
from dfe_engine.sigma.condition import bind, rule_condition
from dfe_engine.sigma.naming import lower_logsource, unmarked
from dfe_engine.sigma.nodes import AllOf, Constant, Node
from dfe_engine.sigma.plain_sql import write_condition
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.sigma.tuning import as_rule


class NoReadableFieldError(ValueError):
    """A rule can't do without the fields its source lacks."""


class TuningFieldError(ValueError):
    """A tuning tests a field the source lacks."""


@dataclass(frozen=True, slots=True)
class BoundRule:
    """A Sigma rule bound to a source's table, its log source test apart.

    Attributes:
        log_source: The events the rule's log source means, true for every one.
        condition: What the rule itself tests.
        missing: The fields the rule tests that the source lacks.
    """

    log_source: Node
    condition: Node
    missing: list[str]


@dataclass(frozen=True, slots=True)
class Converted:
    """A bound rule as SQL.

    Attributes:
        log_source: The log source test, empty where the log source means every event.
        condition: The rule's own condition.
        missing: The fields the rule tests that the source lacks.
        bound_condition: The two as the hunt runner reads them from the rule's file.
    """

    log_source: str
    condition: str
    missing: list[str]
    bound_condition: dict[str, Any]

    @property
    def where(self) -> str:
        """The WHERE clause of the rule run by itself."""
        return _both(self.log_source, self.condition)


def _both(log_source: str, condition: str) -> str:
    return f"({log_source} AND {condition})" if log_source else condition


def bind_rule(
    rule_dict: dict[str, Any], fields: RuleFields, tunings: Mapping[str, SigmaFilter] | None = None
) -> BoundRule:
    """Bind a Sigma rule to a source's table.

    A test on a field the source lacks is false, as on an event without that field, so an
    ``or`` goes on without it. A rule that would then match more is refused.

    Args:
        rule_dict: The rule, as the catalogue holds it.
        fields: How to read each of the source's fields.
        tunings: The filters an event must also pass, by name.

    Returns:
        The log source test, the rule's condition and the fields the source lacks.

    Raises:
        SigmaError: The rule doesn't parse, or holds something no condition can say.
        UnknownMappingError: The source's naming standard doesn't cover the rule's product.
        UnboundLogSourceError: The source can't say which events the log source means.
        NoReadableFieldError: Without its missing fields the rule matches nothing, or
            more than it says.
        TuningFieldError: A tuning tests a field the source lacks.
    """
    rule = SigmaRule.from_dict(rule_dict)
    rule.logsource = lower_logsource(rule.logsource)
    # A renaming may rewrite the rule's log source, so it is read first.
    logsource = rule.logsource
    renaming = fields.renaming(logsource)
    scope, dropped = fields.log_source(logsource)
    bound = bind(rule_condition(rule, renaming), fields)
    missing = sorted(unmarked(name) or name for name in bound.missing)
    if isinstance(bound.condition, Constant):
        raise NoReadableFieldError(f"the source has no field for {', '.join(missing)}")
    if bound.widened:
        gone = ", ".join(sorted(unmarked(name) or name for name in bound.widened))
        raise NoReadableFieldError(
            f"the source has no field for {gone}, which the rule leaves events out by"
        )
    condition = bound.condition
    if tunings:
        log_source = lower_logsource(SigmaRule.from_dict(rule_dict).logsource)
        passed = [
            _tuning(name, as_rule(held, log_source), fields) for name, held in tunings.items()
        ]
        condition = AllOf((condition, *passed))
    return BoundRule(scope, condition, sorted({*missing, *dropped}))


def _tuning(name: str, held: SigmaRule, fields: RuleFields) -> Node:
    """What the tuning *name* lets through, its fields read as the rule's own are."""
    # Joined here and not by pySigma, whose joined rule can't say whose field is missing.
    bound = bind(rule_condition(held, fields.renaming(held.logsource)), fields)
    if bound.missing:
        gone = ", ".join(sorted(unmarked(field) or field for field in bound.missing))
        raise TuningFieldError(
            f"the rule tuning {name!r} tests {gone}, which the source has no field for"
        )
    return bound.condition


def convert_detection_to_where(
    rule_dict: dict[str, Any], fields: RuleFields, tunings: Mapping[str, SigmaFilter] | None = None
) -> Converted:
    """Write a Sigma rule as ClickHouse conditions over a source's table.

    Args:
        rule_dict: The rule, as the catalogue holds it.
        fields: How to read each of the source's fields.
        tunings: The filters an event must also pass, by name.

    Raises:
        SigmaError: The rule doesn't parse, or holds something no condition can say.
        ValueError: The source can't run the rule, for any reason :func:`bind_rule` gives,
            or the hunt runner would refuse its condition, title, author or tags.
    """
    bound = bind_rule(rule_dict, fields, tunings)
    scope = bound.log_source
    log_source = "" if isinstance(scope, Constant) else write_condition(scope, fields)
    condition = write_condition(bound.condition, fields)
    converted = Converted(
        log_source,
        condition,
        bound.missing,
        to_yaml(scope, bound.condition, fields, _both(log_source, condition)),
    )
    if (size := len(converted.where.encode())) > MAX_WHERE_BYTES:
        raise ValueError(f"the condition is {size} bytes, and a hunt can run {MAX_WHERE_BYTES}")
    if refusal := refuse_rule_condition(converted.where):
        raise ValueError(refusal)
    if strip_time_placeholder(converted.where) != converted.where:
        raise ValueError("the condition holds {timestamp_condition}, which a hunt fills")
    # What each detection carries, held to the limits the hunt runner compiles by.
    if refusal := refuse_labels(
        str(rule_dict.get("title") or ""),
        str(rule_dict.get("author") or ""),
        [str(tag) for tag in rule_dict.get("tags") or ()],
    ):
        raise ValueError(refusal)
    return converted
