#  Project:      dfe-engine
#  File:         tests/integration/test_schema/test_stop_during_schema_pass.py
#  Purpose:      dfe-engine run gives the schema lease back when a stop lands mid-pass
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A real ``dfe-engine run`` child, stopped while it creates the manifest's tables.

A lease left behind keeps the next pod NotReady until it expires, which is twice
``clickhouse.bootstrap_wait_seconds``.
"""

import os
import signal
import subprocess
import sys
import time
import uuid

import pytest
from dfe_schemas.clickhouse import PlatformProbe, create_database

from dfe_engine.schema.lock import SchemaLock
from dfe_engine.schema.plan import LOCK_ID, render_one

pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]

_DAEMON = "from dfe_engine.api import run_dev_server; run_dev_server()"
_REACH_SECONDS = 90.0
_STOP_SECONDS = 20.0


@pytest.fixture
def lease(ch_client):
    """The lease on a database that holds the lease table alone, so the pass has work to do."""
    database = f"dfe_stop_{uuid.uuid4().hex[:8]}"
    platform = PlatformProbe(ch_client).platform
    ch_client.command(create_database(database, platform))
    rendered = render_one(LOCK_ID, data_database=database, platform=platform)
    for statement in rendered.statements:
        ch_client.command(statement)
    try:
        yield SchemaLock(ch_client, database=database, table=rendered.name, lease_seconds=60)
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS `{database}` SYNC")


def _daemon_env(tmp_path, ch_params, database: str) -> dict[str, str]:
    env = dict(os.environ)
    # No env file and no ~/.env reach the child, so a developer's stack stays out of it.
    # Without the CI variables it logs as a deployment does, on the sink flush() drains.
    for name in ("DFE_ENGINE_ENV_FILE", "DOTENV_CASCADE", "PYTEST_ADDOPTS", "CI", "GITHUB_ACTIONS"):
        env.pop(name, None)
    env.update(
        {
            "DFE_ENGINE_ENV": "test",
            "DFE_CONFIG_DIR": str(tmp_path / "config"),
            "DFE_ENGINE_STORAGE_PATH": str(tmp_path / "artifacts"),
            "DFE_ENGINE_SECRETS_PATH": str(tmp_path / "secrets"),
            "DFE_ENGINE_GITOPS_ENABLED": "false",
            "DFE_ENGINE_CLICKHOUSE_HOST": str(ch_params["host"]),
            "DFE_ENGINE_CLICKHOUSE_PORT": str(ch_params["port"]),
            "DFE_ENGINE_CLICKHOUSE_USERNAME": ch_params["username"],
            "DFE_ENGINE_CLICKHOUSE_PASSWORD": ch_params["password"],
            "DFE_ENGINE_CLICKHOUSE_SECURE": "false",
            "DFE_ENGINE_CLICKHOUSE_DATA_DATABASE": database,
            "DFE_ENGINE_CLICKHOUSE_BOOTSTRAP_TABLES": "true",
            "METRICS_ADDR": "127.0.0.1:0",
        }
    )
    return env


def test_a_stop_during_the_pass_gives_the_lease_back(ch_client, ch_params, lease, tmp_path):
    log = tmp_path / "daemon.log"

    def said() -> str:
        return log.read_text(encoding="utf-8", errors="replace")[-4000:]

    with log.open("w", encoding="utf-8") as out:
        child = subprocess.Popen(
            [sys.executable, "-c", _DAEMON, "run"],
            cwd=tmp_path,
            env=_daemon_env(tmp_path, ch_params, lease._database),
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + _REACH_SECONDS
        while (held := lease.read()) is None and child.poll() is None:
            assert time.monotonic() < deadline, f"the daemon never took the lease:\n{said()}"
            time.sleep(0.05)
        assert held is not None, said()
        assert not held.released, said()

        child.send_signal(signal.SIGTERM)
        child.wait(timeout=_STOP_SECONDS)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()

    assert child.returncode == 128 + signal.SIGTERM, said()
    assert "schema bootstrap ended by a stop signal" in log.read_text(encoding="utf-8")
    assert lease.acquire(wait_seconds=0), "the next pod had to wait for the lease to expire"
