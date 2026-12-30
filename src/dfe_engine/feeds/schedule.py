#  Project:      dfe-engine
#  File:         feeds/schedule.py
#  Purpose:      Fetch each feed when its interval has passed, and keep what it came to
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The fetches this engine runs: the ones a person asks for and the ones that fall due.

What a fetch came to is held in memory, so a restart fetches every feed once, which
costs nothing where upstream hasn't moved.
"""

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.feeds.fetch import FetchDeps, FetchResult, FetchState, fetch_feed
from dfe_engine.feeds.models import Feed
from dfe_engine.feeds.store import FEEDS, read_feed_files
from dfe_engine.feeds.upstream import failure_reason

_ACTOR = "feeds"


@dataclass(frozen=True, slots=True)
class Tried:
    """The last fetch of one feed, and when it ran."""

    result: FetchResult
    at: datetime
    origin: dict[str, str] | None = None


class FeedFetcher:
    """Runs the fetches of one engine.

    Args:
        deps: What a fetch runs on, built at each use.
        retry_seconds: The longest a failed fetch waits for its next try.
        on_commit: Called after a fetch changed main.
    """

    def __init__(
        self,
        deps: Callable[[], FetchDeps],
        *,
        retry_seconds: int,
        on_commit: Callable[[], None] | None = None,
    ) -> None:
        self._deps = deps
        self._retry_seconds = retry_seconds
        self._on_commit = on_commit
        self._lock = threading.Lock()
        self._tried: dict[str, Tried] = {}

    def last(self, name: str) -> Tried | None:
        """The last fetch of *name* this engine ran."""
        with self._lock:
            return self._tried.get(name)

    def fetch(
        self, name: str, *, actor: str = _ACTOR, confirm: str = "", dry_run: bool = False
    ) -> FetchResult:
        """Fetch one feed now. It blocks.

        Args:
            name: The feed.
            actor: Who a commit names.
            confirm: The hash of a held fetch's stopped rules, which lets it stop them.
            dry_run: Say what it would change. It is neither committed nor remembered.
        """
        # Read before the fetch: a feed moved during it is another upstream's turn.
        origin = self._origin(name)
        try:
            result = fetch_feed(self._deps(), name, actor=actor, confirm=confirm, dry_run=dry_run)
        except Exception as exc:  # one feed's failure is recorded, and the others are fetched
            logger.warning("A feed was not fetched", feed=name, error=type(exc).__name__)
            why = failure_reason(exc)
            said = f": {why}" if why else ""
            result = FetchResult(FetchState.FAILED, f"the fetch failed{said}")
        if dry_run:
            return result
        with self._lock:
            self._tried[name] = Tried(result, datetime.now(UTC), origin)
        if result.state is FetchState.FETCHED and self._on_commit is not None:
            self._on_commit()
        return result

    def _origin(self, name: str) -> dict[str, str] | None:
        try:
            return Feed.model_validate(self._deps().crud.get(FEEDS, name)).origin
        except Exception:  # the fetch says what is wrong with the feed
            return None

    def _is_due(self, name: str, feed: Feed, now: datetime) -> bool:
        if not feed.enabled:
            return False
        if (tried := self.last(name)) is None:
            return True
        wait = feed.every_seconds
        if tried.result.state in (FetchState.FAILED, FetchState.BUSY):
            wait = min(wait, self._retry_seconds)
        return now >= tried.at + timedelta(seconds=wait)

    def due(self, *, now: datetime) -> list[str]:
        """The feeds whose fetch has fallen due at *now*."""
        crud = self._deps().crud
        feeds = read_feed_files(crud).feeds
        with self._lock:
            # What was tried goes with its feed, and with the upstream it named.
            for name, tried in list(self._tried.items()):
                if name not in feeds or tried.origin not in (None, feeds[name].origin):
                    del self._tried[name]
        due = []
        for name, feed in sorted(feeds.items()):
            try:
                if self._is_due(name, feed, now):
                    due.append(name)
            except Exception as exc:  # one feed's due time must not stop the others'
                logger.warning("A feed has no due time", feed=name, error=type(exc).__name__)
        return due

    async def run_forever(self, tick_seconds: float) -> None:
        """Fetch what has fallen due every tick until cancelled, starting a tick after start-up."""
        failing = False
        while True:
            await asyncio.sleep(tick_seconds)
            try:
                for name in await run_blocking(self.due, now=datetime.now(UTC)):
                    await run_blocking(self.fetch, name)
                failing = False
            except Exception as exc:  # a deploy repo that can't be read is read again next tick
                if not failing:
                    logger.warning(
                        "Due feeds not read; trying every tick", error=type(exc).__name__
                    )
                failing = True
