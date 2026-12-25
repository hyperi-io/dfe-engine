#  Project:      dfe-engine
#  File:         gitcrud/attach.py
#  Purpose:      Clone a deploy repo that could not be cloned at start
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Keep trying the clone that failed at start, so the engine takes the deploy repo without a restart."""

import asyncio

from scalo.logger import logger

from dfe_engine.gitops.repo import GitopsRepo


async def until_cloned(repo: GitopsRepo) -> None:
    """Return once *repo* is cloned, trying every ``attach_retry_seconds``."""
    reported = ""
    while True:
        await asyncio.sleep(repo.attach_retry_seconds)
        try:
            await asyncio.to_thread(repo.ensure)
        except Exception as exc:  # the next try may get through, whatever this one met
            # One line for each cause, not one for each try.
            if str(exc) != reported:
                reported = str(exc)
                logger.warning("Deploy repo still not cloned", error=reported)
            continue
        logger.info("Deploy repo cloned")
        return
