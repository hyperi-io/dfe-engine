#  Project:      dfe-engine
#  File:         tests/integration/test_feed_lease_ch.py
#  Purpose:      The feeds lease on a real ClickHouse, and a pass killed while holding it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One engine at a time holds a named lease, and a dead one's runs out."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import clickhouse_connect
import pytest

from dfe_engine.feeds.lease import clickhouse_lease
from dfe_engine.feeds.rule_pass import PassState
from dfe_engine.schema.plan import LOCK_ID, render_one
from tests.support.deploy_remote import remote_files
from tests.support.feed_pass_lab import Lab

pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[2]
_OUTPUTS = ("config/rules/", "config/hunts/")


@pytest.fixture
def lease_database(ch_client, clickhouse_test_database) -> str:
    """The test database with the lease table the schema phase makes."""
    for statement in render_one(LOCK_ID, data_database=clickhouse_test_database).statements:
        ch_client.command(statement)
    return clickhouse_test_database


@pytest.fixture
def ch_client(ch_params):
    """A client with no session, as the engine's is: the renewal queries beside its holder."""
    params: dict[str, Any] = {**ch_params, "autogenerate_session_id": False}
    return clickhouse_connect.get_client(**params)


def _lease(client, database: str, name: str, seconds: int):
    return clickhouse_lease(client, data_database=database, name=name, seconds=seconds)


def test_a_lease_has_one_holder_and_is_free_once_left(ch_client, lease_database):
    with _lease(ch_client, lease_database, "one", 30) as first:
        with _lease(ch_client, lease_database, "one", 30) as second:
            assert (first is not None, second) == (True, None)
        with _lease(ch_client, lease_database, "other", 30) as other:
            assert other is not None
    with _lease(ch_client, lease_database, "one", 30) as after:
        assert after is not None


def test_a_held_lease_is_renewed_past_its_own_length(ch_client, lease_database):
    with _lease(ch_client, lease_database, "long", 3) as held:
        time.sleep(7)
        with _lease(ch_client, lease_database, "long", 3) as second:
            assert second is None
        held.check()


@pytest.mark.parametrize("point", ["counting", "pushing"])
def test_a_pass_killed_part_way_is_finished_once_its_lease_runs_out(
    tmp_path: Path, ch_params, ch_client, lease_database: str, point: str
):
    seconds = 6
    Lab(tmp_path).seed()
    command = [sys.executable, "-m", "tests.support.killed_pass", str(tmp_path)]
    killed = subprocess.run(
        [*command, lease_database, str(seconds), point],
        cwd=_ROOT,
        env={**os.environ, "DFE_TEST_CHILD_CH": json.dumps(ch_params)},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    restarted = Lab(tmp_path)
    restarted.crud.repo.recover_unfinished()
    restarted.lease = lambda name: _lease(ch_client, lease_database, name, seconds)

    while_held = restarted.pass_.run()
    time.sleep(seconds + 1)
    finished = restarted.pass_.run()

    assert while_held.state is PassState.BUSY, while_held.detail
    assert finished.state is PassState.DONE, finished.detail
    assert "config/hunts/feeds_wef.yaml" in remote_files(restarted.remote, _OUTPUTS)
    assert len(remote_files(restarted.remote, _OUTPUTS)) == 2
    assert restarted.pass_.run().state is PassState.SKIPPED
