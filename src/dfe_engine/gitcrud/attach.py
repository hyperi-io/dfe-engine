#  Project:      dfe-engine
#  File:         gitcrud/attach.py
#  Purpose:      Take up a deploy repo that could not be cloned at start
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Retry a deploy repo that failed at start, so the engine takes it up without a restart."""

import asyncio
from collections.abc import Awaitable, Callable

from scalo.logger import logger

from dfe_engine.backoff import jittered
from dfe_engine.gitops.dulwich_auth import redact_credentials
from dfe_engine.gitops.repo import GitopsRepo


async def until_done(
    repo: GitopsRepo,
    attempt: Callable[[], Awaitable[None]],
    *,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Return once *attempt* succeeds, waiting twice as long after each failure.

    Args:
        repo: The repo being taken up, which carries the first and longest waits.
        attempt: Clones the repo and runs what start-up runs on it.
        sleep: Waits the seconds it is given.
    """
    wait = repo.attach_retry_seconds
    reported = ""
    while True:
        await sleep(jittered(wait))
        try:
            await attempt()
        except Exception as exc:  # the next try may get through, whatever this one met
            wait = min(wait * 2, repo.attach_retry_max_seconds)
            repo.next_attach_seconds = wait
            # A parse error of the clone's config quotes the line, which may hold a URL.
            cause = redact_credentials(" ".join([*getattr(exc, "__notes__", []), str(exc)]))
            if cause != reported:
                logger.warning("Deploy repo still not attached", error=cause)
            reported = cause
            continue
        logger.info("Deploy repo attached")
        return
