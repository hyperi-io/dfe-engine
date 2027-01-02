#  Project:      dfe-engine
#  File:         tests/support/throttle_clock.py
#  Purpose:      A sign-in throttle whose waits never run out by themselves
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The sign-in throttle on a stopped clock."""

from functools import partial

import pytest

from dfe_engine.auth import login_throttle


def freeze_throttle_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop the clock of every throttle built from now on, so call this before the app is."""
    frozen = partial(login_throttle.LoginThrottle, now=lambda: 1_000.0)
    monkeypatch.setattr(login_throttle, "LoginThrottle", frozen)
