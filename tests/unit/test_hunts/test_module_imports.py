#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_module_imports.py
#  Purpose:      Every hunts module imports first in a fresh interpreter
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Each ``dfe_engine.hunts`` module, imported before anything else is.

A cycle between two packages shows only from the end that starts it, and the suite's
own imports hide it.
"""

import pkgutil
import subprocess
import sys

import pytest

import dfe_engine.hunts

_MODULES = [m.name for m in pkgutil.iter_modules(dfe_engine.hunts.__path__, "dfe_engine.hunts.")]


@pytest.mark.parametrize("module", _MODULES)
def test_a_hunts_module_imports_on_its_own(module):
    done = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )

    assert done.returncode == 0, done.stderr[-2000:]
