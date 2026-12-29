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
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import clickhouse_connect
import pytest

from dfe_engine.feeds.lease import Held, clickhouse_lease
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


@contextmanager
def _taken(client, database: str, name: str, seconds: int) -> Generator[Held]:
    """The lease, asked for again while a slow claim is given up."""
    until = time.monotonic() + 60
    while True:
        with _lease(client, database, name, seconds) as held:
            if held is not None:
                yield held
                return
        assert time.monotonic() < until, f"the lease {name} was never free"
        time.sleep(0.5)


def test_a_lease_has_one_holder_and_is_free_once_left(ch_client, lease_database):
    with _taken(ch_client, lease_database, "one", 30):
        with _lease(ch_client, lease_database, "one", 30) as second:
            assert second is None
        with _taken(ch_client, lease_database, "other", 30):
            pass
    with _taken(ch_client, lease_database, "one", 30):
        pass


def test_a_held_lease_is_renewed_past_its_own_length(ch_client, lease_database):
    seconds = 9
    with _taken(ch_client, lease_database, "long", seconds) as held:
        # Asked all the way past the length, so no lapse between renewals goes unseen.
        until = time.monotonic() + seconds * 1.5
        while time.monotonic() < until:
            with _lease(ch_client, lease_database, "long", seconds) as second:
                assert second is None
            time.sleep(0.5)
        held.check()


@pytest.mark.parametrize("point", ["counting", "pushing"])
def test_a_pass_killed_part_way_is_finished_once_its_lease_runs_out(
    tmp_path: Path, ch_params, ch_client, lease_database: str, point: str
):
    # Long enough that no host lets it run out between the kill and the first look.
    seconds = 30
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

    restarted.counter.matches = {("x", "beta"): 4210}

    while_held = restarted.pass_.run()
    finished = while_held
    until = time.monotonic() + seconds * 3
    while finished.state is PassState.BUSY and time.monotonic() < until:
        time.sleep(1)
        finished = restarted.pass_.run()

    assert while_held.state is PassState.BUSY, while_held.detail
    assert finished.state is PassState.DONE, finished.detail
    assert "config/hunts/feeds_wef.yaml" in remote_files(restarted.remote, _OUTPUTS)
    assert len(remote_files(restarted.remote, _OUTPUTS)) == 2
    assert restarted.held_orgs() == ["beta"]
    assert restarted.pass_.run().state is PassState.SKIPPED
