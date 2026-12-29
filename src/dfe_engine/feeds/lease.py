#  Project:      dfe-engine
#  File:         feeds/lease.py
#  Purpose:      One engine at a time fetches a feed or works the rules out
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A named lease in the ClickHouse lease table, renewed from a timer while it is held."""

import threading
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from scalo.logger import logger

from dfe_engine.schema.lock import SchemaLock, SchemaLockError
from dfe_engine.schema.plan import LOCK_ID, render_one

type Lease = Callable[[str], AbstractContextManager[Held | None]]
"""Takes the lease of a name, giving None where another holds it."""


class LeaseLostError(RuntimeError):
    """Another claim took the lease, so what was being done must stop."""


class Held:
    """A lease this engine holds.

    Args:
        seconds: The lease's length, or None where the block runs unheld.
    """

    def __init__(self, seconds: float | None = None) -> None:
        self.lost = threading.Event()
        self.seconds = seconds
        self.renewed_at = time.monotonic()

    def check(self) -> None:
        """Run before a write.

        Raises:
            LeaseLostError: The lease was lost.
        """
        # A renewal that is stuck rather than refused says nothing, and the lease has lapsed.
        if self.lost.is_set() or self.lapsed():
            raise LeaseLostError("the lease was lost, so nothing more is written")

    def lapsed(self) -> bool:
        """Whether the lease has run past its length since it was last renewed."""
        return self.seconds is not None and time.monotonic() - self.renewed_at > self.seconds


def _renew(lock: SchemaLock, held: Held, every: float, stop: threading.Event) -> None:
    while not stop.wait(every):
        asked_at = time.monotonic()
        try:
            renewed = lock.renew()
        except SchemaLockError as exc:
            logger.warning("A lease could not be renewed", error=str(exc))
            renewed = None  # the lease still stands, so the next tick asks again
        # A renewal that lands after the expiry can cross another engine's claim.
        if renewed is False or held.lapsed():
            held.lost.set()
            return
        if renewed:
            held.renewed_at = asked_at


@contextmanager
def clickhouse_lease(
    client: Any, *, data_database: str, name: str, seconds: int
) -> Generator[Held | None]:
    """Hold the lease *name*, or give None where another engine holds it.

    A server with no lease table has had no schema phase yet, and the block runs unheld.

    Raises:
        SchemaLockError: The lease could not be read or taken.
    """
    lock_object = render_one(LOCK_ID, data_database=data_database)
    lock = SchemaLock(
        client,
        database=lock_object.database or data_database,
        table=lock_object.name,
        lease_seconds=seconds,
        lock_name=name,
    )
    if not lock.table_exists():
        yield Held()
        return
    held, stop = Held(seconds), threading.Event()
    if not lock.acquire(wait_seconds=0):
        yield None
        return
    renewer = threading.Thread(
        target=_renew, args=(lock, held, seconds / 3, stop), name=f"lease-{name}", daemon=True
    )
    renewer.start()
    try:
        yield held
    finally:
        stop.set()
        renewer.join(timeout=seconds)
        lock.release_or_lapse()
