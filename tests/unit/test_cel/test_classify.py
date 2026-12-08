#  Project:      dfe-engine
#  File:         tests/unit/test_cel/test_classify.py
#  Purpose:      Tests for CEL expression tier classification
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for dfe_engine.cel.classify beyond the scalo-rs parity corpus in test_parity.py."""

import pytest

from dfe_engine.cel.classify import FilterTier, classify_expression


@pytest.mark.parametrize(
    ("expr", "tier", "fields"),
    [
        ('metadata.source == "aws"', FilterTier.TIER1, ()),
        ('path.contains("/api/")', FilterTier.TIER1, ()),
        ('field == "matches"', FilterTier.TIER1, ()),
        ('field == "exists"', FilterTier.TIER1, ()),
        ("items.map(x, x.value)", FilterTier.TIER3, ("items",)),
        ('tags.exists(t, t == "pii")', FilterTier.TIER3, ("tags",)),
    ],
)
def test_tier_and_fields(expr: str, tier: FilterTier, fields: tuple[str, ...]) -> None:
    result = classify_expression(expr)
    assert result.tier == tier
    assert result.fields == fields
    assert (result.checks is not None) == (tier == FilterTier.TIER1)


@pytest.mark.parametrize("expr", ["", "   ", '"unterminated'])
def test_text_with_no_tier_raises(expr: str) -> None:
    with pytest.raises(ValueError):
        classify_expression(expr)
