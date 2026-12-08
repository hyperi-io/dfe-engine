#  Project:      dfe-engine
#  File:         tests/unit/test_cel/test_syntax.py
#  Purpose:      Tests for one-shot CEL syntax check
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for dfe_engine.cel.syntax.check_syntax."""

import pytest

from dfe_engine.cel import FilterTier
from dfe_engine.cel.syntax import check_syntax


class TestValidExpressions:
    def test_has_field_valid(self) -> None:
        r = check_syntax("has(_table)")
        assert r.valid
        assert r.errors == []
        assert r.tier == FilterTier.TIER1
        assert r.description is not None
        assert "_table" in r.description

    def test_field_equals_valid(self) -> None:
        r = check_syntax('status == "poison"')
        assert r.valid
        assert r.tier == FilterTier.TIER1
        assert r.description is not None
        assert "poison" in r.description

    def test_tier2_valid_but_requires_opt_in(self) -> None:
        r = check_syntax("user.role == admin_role")
        assert r.valid
        assert r.tier == FilterTier.TIER2
        assert r.opt_in_required is not None
        assert "allow_cel_filters" in r.opt_in_required

    def test_tier3_valid_but_requires_complex_opt_in(self) -> None:
        r = check_syntax('field.matches("^prod-.*")')
        assert r.valid
        assert r.tier == FilterTier.TIER3
        assert r.opt_in_required is not None
        assert "allow_complex_filters" in r.opt_in_required


class TestInvalidExpressions:
    def test_empty_expression(self) -> None:
        r = check_syntax("")
        assert not r.valid
        assert len(r.errors) > 0

    def test_whitespace_only(self) -> None:
        r = check_syntax("   ")
        assert not r.valid

    def test_invalid_syntax(self) -> None:
        r = check_syntax("this is not valid ((( CEL")
        assert not r.valid
        assert len(r.errors) > 0


class TestProfileMode:
    def test_profile_off_allows_tier3(self) -> None:
        """With check_profile=False, Tier 3 expressions are classified not rejected."""
        r = check_syntax('field.matches("^prod-.*")', check_profile=False)
        assert r.valid
        assert r.tier == FilterTier.TIER3

    def test_profile_on_rejects_iteration(self) -> None:
        """With check_profile=True, iteration functions are profile violations."""
        # the scalo profile allows matches() but bans map/filter/exists/all
        r = check_syntax('tags.exists(t, t == "pii")', check_profile=True)
        assert not r.valid
        assert len(r.errors) > 0


class TestHumanDescriptions:
    @pytest.mark.parametrize(
        ("expr", "check"),
        [
            ("has(_table)", "has(_table)"),
            ('status == "poison"', 'Eq(status, Str("poison"))'),
            ('host.startsWith("prod-")', 'prefix(host, "prod-")'),
        ],
    )
    def test_tier1_description_names_the_check(self, expr: str, check: str) -> None:
        r = check_syntax(expr)
        assert r.description == f"{check} (Tier 1 -- SIMD fast path)"
