#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_security_hardening.py
#  Purpose:      A view's declared CAST type can't close its own brackets
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The CAST type a view declares is written into SQL, so only a type name gets through."""

import pytest

from dfe_engine.fieldmap.remap_view import RemapViewError as SigmaViewError
from dfe_engine.fieldmap.remap_view import _safe_type


class TestCastTypeHardening:
    def test_legit_types_pass(self):
        # Real parametrised types with balanced parens still pass. (The '=' in an
        # Enum literal is outside the charset.)
        assert _safe_type("String") == "String"
        assert _safe_type("UInt32") == "UInt32"
        assert _safe_type("Nullable(String)") == "Nullable(String)"
        assert _safe_type("DateTime64(3)") == "DateTime64(3)"
        assert _safe_type("Array(String)") == "Array(String)"

    def test_premature_close_paren_breakout_rejected(self):
        # 'String) OR (1=1' has an EQUAL ()-count but closes the CAST early - the
        # running-depth check catches the negative dip a bare count would miss.
        with pytest.raises(SigmaViewError):
            _safe_type("String) OR (1=1")

    def test_unbalanced_parens_rejected(self):
        with pytest.raises(SigmaViewError):
            _safe_type("Decimal(10, 2")
