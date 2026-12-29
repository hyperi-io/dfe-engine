#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_daemon_stop_during_startup.py
#  Purpose:      The daemon and the KEDA shim end cleanly on a signal, and config-check agrees with run
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Real children of the engine image, whose ClickHouse is a port nothing listens on.

The schema phase waits ``clickhouse.bootstrap_wait_seconds`` (180 s by default) for
ClickHouse, each attempt on the 60 s resilience budget, so a stop that waits for
startup to return takes minutes.
"""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

# The first refused connect, logged from inside the startup ClickHouse wait.
_IN_THE_WAIT = "ClickHouse unavailable - backing off to retry"
# A child that has not reached the wait by now has failed for some other reason.
_REACH_SECONDS = 60.0
# The wait it would otherwise sit out is minutes long.
_STOP_SECONDS = 10.0

_DAEMON = "from dfe_engine.api import run_dev_server; run_dev_server()"
_SHIM = "from dfe_engine.keda_shim.cli import main; main()"
_EXIT_HOOK = "import atexit; atexit.register(print, 'exit hooks ran'); "
# The engine's own app serves nothing until ClickHouse answers.
_BARE_APP = "import dfe_engine.api as a, fastapi; a.create_app = lambda **_: fastapi.FastAPI(); "


def _unused_port() -> int:
    """A loopback port nothing listens on once this returns."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _daemon_env(tmp_path: Path) -> dict[str, str]:
    """The suite's environment, pointed at a dead ClickHouse and this test's own paths."""
    env = dict(os.environ)
    # No env file and no ~/.env reach the child, so a developer's stack stays out of it.
    for name in ("DFE_ENGINE_ENV_FILE", "DOTENV_CASCADE", "PYTEST_ADDOPTS"):
        env.pop(name, None)
    env.update(
        {
            "DFE_ENGINE_ENV": "test",
            "DFE_CONFIG_DIR": str(tmp_path / "config"),
            "DFE_ENGINE_STORAGE_PATH": str(tmp_path / "artifacts"),
            "DFE_ENGINE_SECRETS_PATH": str(tmp_path / "secrets"),
            "DFE_ENGINE_GITOPS_ENABLED": "false",
            "DFE_ENGINE_CLICKHOUSE_HOST": "127.0.0.1",
            "DFE_ENGINE_CLICKHOUSE_PORT": str(_unused_port()),
            "DFE_ENGINE_CLICKHOUSE_SECURE": "false",
            "DFE_ENGINE_CLICKHOUSE_BOOTSTRAP_TABLES": "true",
            "DFE_ENGINE_API_HOST": "127.0.0.1",
            "DFE_ENGINE_API_PORT": str(_unused_port()),
            "DFE_ENGINE_KEDA_SHIM_HOST": "127.0.0.1",
            "DFE_ENGINE_KEDA_SHIM_PORT": str(_unused_port()),
            "METRICS_ADDR": "127.0.0.1:0",
        }
    )
    return env


def _read(log: Path) -> str:
    return log.read_text(encoding="utf-8", errors="replace")


def _wait_for(log: Path, text: str, child: subprocess.Popen) -> None:
    """Return once the child has logged ``text``, or fail with what it did log."""
    deadline = time.monotonic() + _REACH_SECONDS
    while time.monotonic() < deadline and child.poll() is None:
        if text in _read(log):
            return
        time.sleep(0.2)
    pytest.fail(f"the daemon never logged {text!r}:\n{_read(log)[-4000:]}")


def _stopped(
    tmp_path: Path, code: str, *argv: str, ready: str, sig: signal.Signals
) -> tuple[int, str]:
    """Start ``code``, send it ``sig`` once it logs ``ready``, and return its status and log."""
    log = tmp_path / "daemon.log"
    with log.open("w", encoding="utf-8") as out:
        child = subprocess.Popen(
            [sys.executable, "-c", code, *argv],
            cwd=tmp_path,
            env=_daemon_env(tmp_path),
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    try:
        _wait_for(log, ready, child)
        child.send_signal(sig)
        try:
            status = child.wait(timeout=_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            pytest.fail(
                f"still running {_STOP_SECONDS:.0f}s after {sig.name}:\n{_read(log)[-4000:]}"
            )
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    return status, _read(log)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_stop_during_the_clickhouse_wait_ends_the_daemon_at_once(tmp_path, sig):
    status, said = _stopped(tmp_path, _DAEMON, "run", ready=_IN_THE_WAIT, sig=sig)

    # The status a shell gives a process the signal ended.
    assert status == 128 + sig, said[-4000:]
    assert "Traceback" not in said


@pytest.mark.parametrize(
    ("code", "argv"),
    [(_BARE_APP + _EXIT_HOOK + _DAEMON, ["run"]), (_EXIT_HOOK + _SHIM, [])],
    ids=["api", "keda-shim"],
)
def test_sigterm_ends_a_running_server_through_its_exit_hooks(tmp_path, code, argv):
    status, said = _stopped(tmp_path, code, *argv, ready="Uvicorn running on", sig=signal.SIGTERM)

    assert status == 0, said[-4000:]
    assert "Finished server process" in said
    assert "exit hooks ran" in said
    assert "Traceback" not in said


@pytest.mark.parametrize(
    ("secret", "status", "says"),
    [
        ("hunter2-7f3a", 1, "api.jwt_secret must be at least 32 bytes"),
        ("hunter2-7f3a" * 3, 0, "configuration is valid"),
    ],
    ids=["refused", "accepted"],
)
def test_config_check_gives_the_verdict_run_would(tmp_path, secret, status, says):
    done = subprocess.run(
        [sys.executable, "-c", _DAEMON, "config-check"],
        cwd=tmp_path,
        env=_daemon_env(tmp_path) | {"DFE_ENGINE_API_JWT_SECRET": secret},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_REACH_SECONDS,
        check=False,
    )

    said = done.stdout + done.stderr
    assert done.returncode == status, said[-4000:]
    assert says in said
    assert "hunter2" not in said
