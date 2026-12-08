#  Project:      dfe-engine
#  File:         src/dfe_engine/cel/classify.py
#  Purpose:      CEL expression tiers, as scalo-rs's transport filter assigns them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""CEL expression tiers, as scalo-rs's transport filter assigns them.

- **Tier 1** -- an expression grippo lowers to checks over the raw record,
  with no CEL engine.
- **Tier 2** -- any other CEL. Requires ``allow_cel_filters_in/out``.
- **Tier 3** -- CEL calling a regex, iteration or time function. Requires
  ``allow_complex_filters_in/out``.

scalo-rs ``src/transport/filter/classify.rs`` applies the same rule, and
``tests/fixtures/cel_classifier_parity.json`` holds both to one corpus.
"""

from dataclasses import dataclass
from enum import StrEnum

from scalo.grippo import Program, Refusal, names


class FilterTier(StrEnum):
    """Performance tier for a filter expression."""

    TIER1 = "tier1"
    """grippo's checks over the raw record. Always enabled."""

    TIER2 = "tier2"
    """Standard CEL. Requires allow_cel_filters."""

    TIER3 = "tier3"
    """Complex CEL. Requires allow_complex_filters."""


@dataclass(frozen=True, slots=True)
class ClassifyResult:
    """The tier of one expression.

    Attributes:
        tier: The expression's tier.
        fields: The field paths a Tier 2 or 3 expression reads, in the order first read.
        checks: grippo's checks for a Tier 1 expression, on one line.
    """

    tier: FilterTier
    fields: tuple[str, ...] = ()
    checks: str | None = None


# The calls that make an expression Tier 3, as scalo-rs lists them.
_RESTRICTED_FUNCTIONS = frozenset(
    (
        "matches",
        "map",
        "filter",
        "exists",
        "all",
        "exists_one",
        "existsOne",
        "timestamp",
        "duration",
    )
)


def classify_expression(expr: str) -> ClassifyResult:
    """Classify a CEL expression into a performance tier.

    Raises:
        ValueError: If the expression is empty, or text CEL's lexer can't read.

    Examples:
        >>> classify_expression("has(_table)").tier
        <FilterTier.TIER1: 'tier1'>
        >>> classify_expression("user.role == admin_role").tier
        <FilterTier.TIER2: 'tier2'>
        >>> classify_expression('field.matches("^prod-.*")').tier
        <FilterTier.TIER3: 'tier3'>
    """
    trimmed = expr.strip()
    if not trimmed:
        raise ValueError("empty expression")

    try:
        program = Program.compile(trimmed, root_presence=True, missing_parent_false=True)
    except Refusal:
        pass
    else:
        return ClassifyResult(tier=FilterTier.TIER1, checks=program.explain())

    try:
        read = names(trimmed)
    except Refusal as exc:
        raise ValueError(str(exc)) from exc
    restricted = any(call.name in _RESTRICTED_FUNCTIONS for call in read.calls)
    tier = FilterTier.TIER3 if restricted else FilterTier.TIER2
    return ClassifyResult(tier=tier, fields=tuple(read.fields))
