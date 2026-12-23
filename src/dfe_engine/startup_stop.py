#  Project:      dfe-engine
#  File:         startup_stop.py
#  Purpose:      Points in startup where a stop signal may end the process
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Points in startup where a stop signal may end the process.

uvicorn acts on a stop signal only once startup returns, and startup can wait
minutes for ClickHouse or the broker. A wait marked here holds nothing a stop has to
finish -- no deploy-repo write, no DDL -- so the daemon's server ends the process
when a signal lands inside one (:class:`~dfe_engine.api.server.DaemonServer`).

A signal that lands elsewhere is recorded. The schema pass reads it between two
objects and gives its lease back before the process ends, because a lease left behind
keeps the next pod NotReady until it expires.
"""

import os
import threading
from collections.abc import Generator
from contextlib import contextmanager

from scalo.logger import flush

# Process-wide because a signal handler is, and set only by the main thread it runs on.
_main_thread_waiting = threading.Event()
_stop_signals: list[int] = []


@contextmanager
def stoppable_wait() -> Generator[None]:
    """Mark the block as a wait a stop signal may end, when the main thread runs it.

    The schema retry runs the same waits on its own thread while the main thread may
    be mid-write, so only the main thread's wait counts.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    _main_thread_waiting.set()
    # Read after the set, so a signal on either side of it ends the process.
    exit_if_stopped()
    try:
        yield
    finally:
        _main_thread_waiting.clear()


def main_thread_waiting() -> bool:
    """Whether the main thread is inside a :func:`stoppable_wait` block."""
    return _main_thread_waiting.is_set()


def record_stop(sig: int) -> None:
    """Record a stop signal that landed before startup returned."""
    _stop_signals.append(sig)


def stop_requested() -> bool:
    """Whether a stop signal has landed since the process started."""
    return bool(_stop_signals)


def exit_if_stopped() -> None:
    """End the process if a stop signal has landed, when the main thread holds nothing to finish.

    The status is 128 plus the signal number, the one a shell gives a process that
    signal ended.
    """
    if _stop_signals and threading.current_thread() is threading.main_thread():
        # os._exit skips the exit hook that writes the queued log lines.
        flush()
        # PID 1 ignores a signal re-raised under its default action, so exit outright.
        os._exit(128 + _stop_signals[0])
