#  Project:      dfe-engine
#  File:         tests/support/breakglass_switch.py
#  Purpose:      Turn the break-glass account off or on as an operator's commit does
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The break-glass switch is a key in the deploy repo's auth.yaml, which only people write."""

from dfe_engine.auth import breakglass
from dfe_engine.gitcrud.engine import GitCrud


def set_enabled(crud: GitCrud, enabled: bool, actor: str) -> None:
    """Commit the flag to auth.yaml."""
    crud.set_key(breakglass.CLASS, breakglass.NAME, breakglass.KEY_ENABLED, enabled, actor)
