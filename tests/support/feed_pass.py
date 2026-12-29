#  Project:      dfe-engine
#  File:         tests/support/feed_pass.py
#  Purpose:      Run the app's own rule pass by hand
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The app's own rule pass, run by a test instead of its timer."""

from contextlib import nullcontext
from dataclasses import replace
from typing import Any

from dfe_engine.feeds.lease import Held


def pass_now(app: Any, *, busy: bool = False) -> Any:
    """Run the app's own pass on a lease this process holds, else one another holds."""
    deps = app.state.rule_pass._deps
    app.state.rule_pass._deps = lambda: replace(
        deps(), lease=lambda _: nullcontext(None if busy else Held())
    )
    try:
        return app.state.rule_pass.run()
    finally:
        app.state.rule_pass._deps = deps
