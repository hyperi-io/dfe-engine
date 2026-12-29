#  Project:      dfe-engine
#  File:         tests/support/killed_pass.py
#  Purpose:      A process running the feeds pass, killed part way
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Run as ``python -m tests.support.killed_pass LAB DATABASE SECONDS POINT``.

The client parameters are JSON in ``DFE_TEST_CHILD_CH``. The process takes SIGKILL at
POINT, holding the pass's lease: ``counting`` in a trial, ``pushing`` after the commit.
"""

import functools
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import clickhouse_connect

from dfe_engine.feeds.lease import clickhouse_lease
from dfe_engine.feeds.rule_pass import PassState
from tests.support.feed_pass_lab import Lab


def _die(*_args: Any, **_kwargs: Any) -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def main(lab_dir: str, database: str, seconds: str, point: str) -> None:
    client = clickhouse_connect.get_client(**json.loads(os.environ["DFE_TEST_CHILD_CH"]))
    lab = Lab(Path(lab_dir))
    lab.lease = functools.partial(_leased, client, database=database, seconds=int(seconds))
    match point:
        case "counting":
            lab.counter.meanwhile = _die
        case "pushing":
            lab.crud.repo._push_tracked = _die
    # A claim too slow to count reads as busy, so it is asked again.
    until = time.monotonic() + 60
    while lab.pass_.run().state is PassState.BUSY and time.monotonic() < until:
        time.sleep(0.5)


def _leased(client: Any, name: str, *, database: str, seconds: int) -> Any:
    return clickhouse_lease(client, data_database=database, name=name, seconds=seconds)


if __name__ == "__main__":
    main(*sys.argv[1:])
