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
from uvicorn.config import STARTUP_FAILURE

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
_FAILING_APP = """
import contextlib, fastapi

@contextlib.asynccontextmanager
async def refuse(_app):
    raise RuntimeError("this start-up is refused")
    yield

def failing(*_, **__):
    return fastapi.FastAPI(lifespan=refuse)

"""
_FAILING_DAEMON = _FAILING_APP + "import dfe_engine.api as a; a.create_app = failing\n" + _DAEMON
_FAILING_SHIM = (
    _FAILING_APP + "import dfe_engine.keda_shim.cli as c; c.served_app = failing\n" + _SHIM
)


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
            # So no error message is wrapped.
            "COLUMNS": "1000",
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


def _run_to_the_end(tmp_path: Path, code: str, *argv: str, **env: str) -> tuple[int, str]:
    """Run ``code`` until it exits by itself, and return its status and everything it said."""
    done = subprocess.run(
        [sys.executable, "-c", code, *argv],
        cwd=tmp_path,
        env=_daemon_env(tmp_path) | env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_REACH_SECONDS,
        check=False,
    )
    return done.returncode, done.stdout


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
    ("code", "argv"),
    [(_FAILING_DAEMON, ["run"]), (_FAILING_SHIM, [])],
    ids=["api", "keda-shim"],
)
def test_a_failed_start_up_gives_a_failing_status(tmp_path, code, argv):
    status, said = _run_to_the_end(tmp_path, code, *argv)

    assert "this start-up is refused" in said, said[-4000:]
    assert status == STARTUP_FAILURE, said[-4000:]


_SECRET = "hunter2-7f3a"


@pytest.mark.parametrize(
    ("env", "says"),
    [
        ({"DFE_ENGINE_API_JWT_SECRET": _SECRET}, "api.jwt_secret must be at least 32 bytes"),
        ({"DFE_ENGINE_API_FORWARDED_ALLOW_IPS": "10.0.0.0/99"}, "'10.0.0.0/99' is not an IP"),
        ({"DFE_ENGINE_FIELDMAPS_DEFAULT_STANDARD": "nosuch"}, "'nosuch' has no field map"),
        ({"DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD": _SECRET * 7}, "a longer one can never be issued"),
        (
            {
                "DFE_ENGINE_ENV": "production",
                "DFE_ENGINE_AUTH_ENABLED": "true",
                "DFE_ENGINE_API_JWT_SECRET": _SECRET * 3,
            },
            "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD is unset or 'changeme'",
        ),
        (
            {"DFE_ENGINE_API_TLS_CERT_FILE": "no.crt", "DFE_ENGINE_API_TLS_KEY_FILE": "no.key"},
            "api.tls can't load its files (no.crt, no.key)",
        ),
    ],
    ids=["jwt-secret", "proxies", "standard", "long-password", "no-password", "tls-files"],
)
def test_config_check_and_run_refuse_a_setting_in_the_same_words(tmp_path, env, says):
    checked, verdict = _run_to_the_end(tmp_path, _DAEMON, "config-check", **env)
    ran, refusal = _run_to_the_end(tmp_path, _DAEMON, "run", **env)

    assert (checked, ran) == (1, 1), verdict[-2000:] + refusal[-2000:]
    reason = verdict.split("configuration invalid: ", 1)[1].strip()
    assert says in reason
    assert reason in refusal
    assert _SECRET not in verdict + refusal


def test_config_check_passes_settings_run_starts_on(tmp_path):
    status, said = _run_to_the_end(
        tmp_path, _DAEMON, "config-check", DFE_ENGINE_API_JWT_SECRET=_SECRET * 3
    )

    assert status == 0, said[-4000:]
    assert "configuration is valid" in said
    assert _SECRET not in said


def test_config_check_names_the_checks_left_to_run(tmp_path):
    status, said = _run_to_the_end(tmp_path, _DAEMON, "config-check", "--help")

    assert status == 0, said[-4000:]
    assert "the deploy repo says whether the local admin still needs a password" in said
    assert "hunts.lookup_databases" in said
