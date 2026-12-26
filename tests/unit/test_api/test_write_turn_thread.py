#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_write_turn_thread.py
#  Purpose:      A background thread's work takes the turn an API write takes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The view converge runs on a thread and must not run beside a deploy or a delete."""

import asyncio

from fastapi import FastAPI, Request

from dfe_engine.api.write_turn import write_turn, write_turn_from_thread


async def test_a_threads_work_waits_for_the_write_in_flight():
    app = FastAPI()
    request = Request({"type": "http", "method": "POST", "app": app, "headers": []})
    run = write_turn_from_thread(app, asyncio.get_running_loop())
    order: list[str] = []

    async with write_turn(request):
        waiting = asyncio.create_task(asyncio.to_thread(run, lambda: order.append("thread")))
        await asyncio.sleep(0.2)
        order.append("write done")
    await asyncio.wait_for(waiting, 10)

    assert order == ["write done", "thread"]
