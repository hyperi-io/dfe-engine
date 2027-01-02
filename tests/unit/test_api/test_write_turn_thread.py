#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_write_turn_thread.py
#  Purpose:      A background thread's work takes the turn an API write takes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The view converge runs on a thread and must not run beside a deploy or a delete."""

import asyncio
import threading

import pytest
from fastapi import FastAPI, Request

from dfe_engine.api.write_turn import turn_for_app, write_turn, write_turn_from_thread
from tests.support.held_callers import caller_in_group, define_role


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


@pytest.mark.timeout(60)
def test_a_second_clients_write_waits_for_the_turn_then_runs(client, app, api_settings):
    define_role(app, "engineer", ["helmvars:*"], scoped=False)
    caller = caller_in_group(app, api_settings, "engineer", roles=["engineer"], org_ids=[])
    order: list[str] = []
    held = threading.Event()

    async def hold() -> None:
        async with turn_for_app(app)():
            held.set()
            while not app.state.write_turn.statistics().tasks_waiting:
                await asyncio.sleep(0.01)
            order.append("turn given up")

    holding = client.portal.start_task_soon(hold)
    assert held.wait(5)
    caller.put("/api/v1/helm/files/none-values/vars/a.b", json={"value": "x"})
    order.append("answered")

    assert order == ["turn given up", "answered"]
    holding.result(5)
