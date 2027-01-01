#  Project:      dfe-engine
#  File:         api/write_turn.py
#  Purpose:      Mutating requests take turns without holding the event loop
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One mutating request at a time on the routers whose handlers run on worker threads.

A write there reads, changes and commits several deploy-repo documents, and on a
Compose deployment renders the app configs through fixed temporary paths, so two
running side by side would interleave those steps. The turn is awaited on the event
loop, so a queued write holds no worker thread and no read waits for it.
"""

import asyncio
import contextlib
import functools
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager

import anyio
import anyio.to_thread
from fastapi import Depends, FastAPI, Request

from dfe_engine.api.metrics import ApiMetrics
from dfe_engine.api.middleware.console_reads import (
    read_under_budget,
    read_under_budget_on_dry_run,
)

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# The spellings pydantic reads as true in a query string.
_TRUE = frozenset({"1", "on", "t", "true", "y", "yes"})


@contextlib.asynccontextmanager
async def write_turn(request: Request) -> AsyncGenerator[None]:
    """Hold until no other mutating request is in flight, for a route that writes in only part of its work."""
    state = request.app.state
    lock = getattr(state, "write_turn", None)
    if lock is None:
        # Created on the event loop with no await between the check and the set.
        lock = state.write_turn = anyio.Lock()
    if lock.locked():
        metrics = getattr(state, "api_metrics", None) or ApiMetrics()
        metrics.write_held(request.method)
    async with lock:
        yield


@contextlib.asynccontextmanager
async def background_write_turn(request: Request) -> AsyncGenerator[None]:
    """The write turn for a write no request is waiting on, with one such write queued at a time.

    Writes started together would otherwise all queue for the turn ahead of a request that arrives after them. The turn is not re-entrant, so a path a request already runs in turn must not take this.
    """
    state = request.app.state
    lane = getattr(state, "background_write_lane", None)
    if lane is None:
        lane = state.background_write_lane = anyio.Lock()
    async with lane, write_turn(request):
        yield


def turn_for_app(app: FastAPI) -> Callable[[], AbstractAsyncContextManager[None]]:
    """The background write turn, for work the app starts outside any request."""
    # The turn reads request.app, as an API write does.
    request = Request({"type": "http", "method": "POST", "app": app, "headers": []})
    return functools.partial(background_write_turn, request)


def write_turn_from_thread(
    app: FastAPI, loop: asyncio.AbstractEventLoop
) -> Callable[[Callable[[], None]], None]:
    """A runner that does a thread's work inside the write turn, on the app's loop.

    For a background thread that writes what an API write also writes. Never call it
    on the loop itself, which it would block.
    """
    turn = turn_for_app(app)

    async def in_turn(work: Callable[[], None]) -> None:
        async with turn():
            await anyio.to_thread.run_sync(work)

    def run(work: Callable[[], None]) -> None:
        asyncio.run_coroutine_threadsafe(in_turn(work), loop).result()

    return run


def _only_reads(request: Request) -> bool:
    """Whether this POST is one that only reads, which its console budget marks."""
    dependant = getattr(request.scope.get("route"), "dependant", None)
    calls = {d.call for d in dependant.dependencies} if dependant else set()
    if read_under_budget in calls:
        return True
    dry_run = request.query_params.get("dry_run", "").lower()
    return read_under_budget_on_dry_run in calls and dry_run in _TRUE


async def take_write_turn(request: Request) -> AsyncIterator[None]:
    """Hold a mutating request until no other one is in flight. Reads pass straight through."""
    if request.method in _READ_METHODS or _only_reads(request):
        yield
        return
    async with write_turn(request):
        yield


WRITE_TURN = Depends(take_write_turn)
"""The dependency a router or route declares to put its writes in turn."""

__all__ = [
    "WRITE_TURN",
    "background_write_turn",
    "take_write_turn",
    "write_turn",
    "write_turn_from_thread",
]
