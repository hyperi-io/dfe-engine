#  Project:      dfe-engine
#  File:         src/dfe_engine/cel/syntax.py
#  Purpose:      Fast CEL syntax check + tier classification (one-shot for UI)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""One-shot CEL syntax check for UI live validation.

Designed for the TS UI use case: user types a CEL expression in a text
field, the UI POSTs the string, and gets back a structured result with:

- Whether the syntax is valid (via real CEL parser from scalo)
- Profile violations (DFE-disallowed functions)
- The performance tier (Tier 1 / 2 / 3) -- unique to dfe-engine
- Referenced fields (for Tier 2/3)
- A one-line description of what the filter does
- Suggested config changes if the expression needs an opt-in tier

## Architecture

This module layers THREE independent checks:

1. **Syntax** -- delegated to ``scalo.expression.validate()`` which
   wraps the real ``common-expression-language`` package (same Rust
   ``cel-interpreter`` v0.10.0 that scalo-rs uses at runtime). Zero drift
   between UI validation and runtime behaviour.

2. **DFE profile** -- also from ``scalo.expression`` -- rejects
   disallowed functions (regex, iteration, time) when the profile is
   strict.

3. **Tier classification** -- scalo-rs's rule from
   ``src/transport/filter/classify.rs``, run on the same grippo lowering.
   Classifies expressions into performance tiers for transport filter gating.

All checks are fast (<1ms) -- suitable for live validation as the user
types in the UI.
"""

from dataclasses import dataclass, field

from scalo.expression import ProfileConfig
from scalo.expression import validate as scalo_validate

from dfe_engine.cel.classify import FilterTier, classify_expression

# Classifying reports a regex, iteration or time call as Tier 3, so only its syntax can fail it.
_SYNTAX_ONLY = ProfileConfig(allow_regex=True, allow_iteration=True, allow_time=True)


@dataclass
class SyntaxCheckResult:
    """Result of a one-shot CEL syntax check.

    Attributes:
        valid: True if the expression is syntactically valid CEL AND passes
            the DFE profile check.
        errors: List of error messages (syntax errors + profile violations).
        tier: Performance tier (only set if valid=True).
        fields: Fields referenced by the expression (Tier 2/3 only).
        description: Human-readable description of what the filter does.
        opt_in_required: Config key the operator needs to enable (if any).
    """

    valid: bool
    errors: list[str] = field(default_factory=list)
    tier: FilterTier | None = None
    fields: list[str] = field(default_factory=list)
    description: str | None = None
    opt_in_required: str | None = None


def check_syntax(
    expression: str,
    *,
    check_profile: bool = False,
) -> SyntaxCheckResult:
    """Perform a one-shot syntax check + tier classification on a CEL expression.

    This is the recommended entry point for UI live validation. Returns a
    `SyntaxCheckResult` with everything the UI needs to render feedback --
    syntax errors, tier badge, field references, plain-English description,
    and any opt-in required.

    Args:
        expression: CEL expression string to check.
        check_profile: If True, also apply DFE profile restrictions
            (reject regex/iteration/time functions). Default False because
            for transport filters we want to classify Tier 3 expressions,
            not reject them.

    Examples:
        >>> r = check_syntax("has(_table)")
        >>> r.valid
        True
        >>> r.tier
        <FilterTier.TIER1: 'tier1'>

        >>> r = check_syntax("")
        >>> r.valid
        False

        >>> r = check_syntax('severity > 3 && source != "internal"')
        >>> r.tier
        <FilterTier.TIER2: 'tier2'>
        >>> r.opt_in_required
        'expression.allow_cel_filters_in (or _out)'
    """
    # Step 1: Tier classification via text pattern matching (fast, matches scalo-rs)
    try:
        classification = classify_expression(expression)
    except ValueError as e:
        return SyntaxCheckResult(valid=False, errors=[str(e)])

    # Step 2: For Tier 2/3 (expressions that actually run through the CEL engine
    # at runtime), validate syntax via the real CEL parser. Tier 1 expressions
    # bypass the CEL engine entirely in scalo-rs, so we skip the strict CEL
    # parser check for them -- scalo-rs accepts `has(bareword)` even though real
    # CEL requires `has(qualified.path)`.
    if classification.tier != FilterTier.TIER1:
        # None is the config cascade's profile, which refuses regex, iteration and time.
        scalo_errors = scalo_validate(expression, None if check_profile else _SYNTAX_ONLY)
        if scalo_errors:
            return SyntaxCheckResult(valid=False, errors=scalo_errors)

    result = SyntaxCheckResult(
        valid=True,
        tier=classification.tier,
        fields=list(classification.fields),
    )

    if classification.tier == FilterTier.TIER1:
        result.description = f"{classification.checks} (Tier 1 -- SIMD fast path)"

    if classification.tier == FilterTier.TIER2:
        result.description = _describe_tier2(result.fields)
        result.opt_in_required = "expression.allow_cel_filters_in (or _out)"

    if classification.tier == FilterTier.TIER3:
        result.description = _describe_tier3(result.fields)
        result.opt_in_required = "expression.allow_complex_filters_in (or _out)"

    return result


def _describe_tier2(fields: list[str]) -> str:
    if not fields:
        return "compound CEL expression (Tier 2 -- requires CEL engine)"
    return f"compound CEL on {', '.join(fields)} (Tier 2 -- requires CEL engine)"


def _describe_tier3(fields: list[str]) -> str:
    if not fields:
        return "complex CEL expression with regex/iteration/time (Tier 3)"
    return f"complex CEL on {', '.join(fields)} (Tier 3 -- regex/iteration/time)"
