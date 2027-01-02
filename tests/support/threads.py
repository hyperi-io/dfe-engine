#  Project:      dfe-engine
#  File:         tests/support/threads.py
#  Purpose:      Bounded waits on the threads a test starts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Wait on a test's threads for a bounded time, and fail with every stack when one is stuck."""

import faulthandler
import tempfile
import threading
import time
from collections.abc import Callable

import pytest
from fastapi import FastAPI


def stacks() -> str:
    """Return every thread's stack, as faulthandler prints it."""
    with tempfile.TemporaryFile("w+") as out:
        faulthandler.dump_traceback(out, all_threads=True)
        out.seek(0)
        return out.read()


def join_or_fail(*threads: threading.Thread, seconds: float) -> None:
    """Wait up to ``seconds`` for the threads, and fail naming each still running, with every stack.

    A thread that was never started is skipped.
    """
    deadline = time.monotonic() + seconds
    started = [thread for thread in threads if thread.ident is not None]
    for thread in started:
        thread.join(max(0.0, deadline - time.monotonic()))
    stuck = [thread.name for thread in started if thread.is_alive()]
    if stuck:
        pytest.fail(f"still running after {seconds:.0f}s: {stuck}\n{stacks()}")


def wait_until(condition: Callable[[], object], *, seconds: float = 60) -> None:
    """Wait up to ``seconds`` for *condition* to be true, and fail with every stack."""
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= deadline:
            pytest.fail(f"still not true after {seconds:.0f}s\n{stacks()}")
        time.sleep(0.01)


def queued_for_turn(app: FastAPI) -> int:
    """Return how many writes are waiting for the app's write turn."""
    lock = getattr(app.state, "write_turn", None)
    return 0 if lock is None else lock.statistics().tasks_waiting
