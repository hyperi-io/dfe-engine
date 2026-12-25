#  Project:      dfe-engine
#  File:         api/middleware/console_reads.py
#  Purpose:      A request a person waits on gives up on a down ClickHouse quickly
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Hold the ClickHouse reads of a console request to the interactive budget.

Every GET and HEAD is one. A route that reads through a POST depends on
:func:`read_under_budget`. Writes keep the data-plane budget.
"""

import contextlib
from collections.abc import AsyncIterator

from scalo.api import DryRun
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from dfe_engine.clickhouse.clickhouse_manager import console_read

_READ_METHODS = frozenset({"GET", "HEAD"})


class ConsoleReadMiddleware:
    """Serve every GET and HEAD inside :func:`console_read`."""

    def __init__(self, app: ASGIApp, *, budget_seconds: float) -> None:
        self.app = app
        self.budget_seconds = budget_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the request under the budget where it only reads."""
        if scope["type"] != "http" or scope["method"] not in _READ_METHODS:
            await self.app(scope, receive, send)
            return
        with console_read(self.budget_seconds):
            await self.app(scope, receive, send)


async def read_under_budget(request: Request) -> AsyncIterator[None]:
    """Route dependency for a POST that only reads and that a person waits on."""
    with console_read(request.app.state.settings.clickhouse.interactive_budget_seconds):
        yield


async def read_under_budget_on_dry_run(request: Request, dry_run: DryRun) -> AsyncIterator[None]:
    """Route dependency for a POST that only reads when ``dry_run`` is set."""
    budget = request.app.state.settings.clickhouse.interactive_budget_seconds
    with console_read(budget) if dry_run else contextlib.nullcontext():
        yield
