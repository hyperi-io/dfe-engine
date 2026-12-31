#  Project:      dfe-engine
#  File:         tests/unit/test_cli_auto/test_sign_in.py
#  Purpose:      `dfe` run as a process: its password prompt, and a profile folder it can't write
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Each case runs ``dfe`` as its own process, against the engine where it signs in."""

import json
import os
import pty
import subprocess
import sys
import termios
import time
from collections.abc import Generator
from pathlib import Path

import pytest
import uvicorn
from scalo.cli.openapi import Credential, Store

from dfe_engine.api.app import create_app
from tests.support.accounts import admin_on_its_own_password
from tests.support.uvicorn_access import running_server
from tests.unit.test_cli_auto.conftest import ADMIN_PASSWORD

DFE = [sys.executable, "-m", "dfe_engine.cli.auto.main"]
REAUTH = ["auth", "reauth", "--target", "admin"]


@pytest.fixture
def home(tmp_path) -> Path:
    return tmp_path / "profile"


@pytest.fixture
def engine(api_settings) -> Generator[str]:
    """The URL of a running engine whose admin signs in with ``ADMIN_PASSWORD``."""
    app = create_app(settings=api_settings)

    def config(port: int) -> uvicorn.Config:
        return uvicorn.Config(app, port=port, log_config=None)

    with running_server(config) as port:
        admin_on_its_own_password(app)
        yield f"http://127.0.0.1:{port}"


def _env(home: Path) -> dict[str, str]:
    kept = {name: value for name, value in os.environ.items() if not name.startswith("DFE_")}
    return {**kept, "DFE_ENGINE_CONFIG_HOME": str(home), "LOG_LEVEL": "ERROR", "COLUMNS": "200"}


def _piped(home: Path, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*DFE, *args], env=_env(home), input=stdin, capture_output=True, text=True, timeout=60
    )


def _typed(home: Path, *args: str, answer: str) -> tuple[int, str, str]:
    """Run ``dfe`` on a terminal and type *answer* once it has turned the echo off.

    Returns:
        The exit code, all the terminal showed, and stdout, which is not the terminal.
    """
    terminal, its_end = pty.openpty()
    with subprocess.Popen(
        [*DFE, *args],
        env=_env(home),
        stdin=its_end,
        stdout=subprocess.PIPE,
        stderr=its_end,
        text=True,
        start_new_session=True,
    ) as process:
        os.close(its_end)
        # Input typed before the prompt turns the echo off is thrown away.
        deadline = time.monotonic() + 60
        while process.poll() is None and termios.tcgetattr(terminal)[3] & termios.ECHO:
            assert time.monotonic() < deadline, "the echo stayed on"
            time.sleep(0.02)
        if process.poll() is None:
            os.write(terminal, answer.encode() + b"\n")
        stdout, _ = process.communicate(timeout=60)
    shown = os.read(terminal, 65536).decode()
    os.close(terminal)
    return process.returncode, shown, stdout


def test_the_prompt_signs_in_and_never_shows_the_password(engine, home):
    signed_in = _typed(home, "login", "--url", engine, "-u", "admin", answer=ADMIN_PASSWORD)
    granted = _typed(home, *REAUTH, "--output", "json", answer=ADMIN_PASSWORD)

    for code, shown, stdout in (signed_in, granted):
        assert code == 0, shown
        assert "Password" in shown
        assert ADMIN_PASSWORD not in shown + stdout
    assert "logged in as admin" in signed_in[2]
    assert json.loads(granted[2])["grant"]


@pytest.mark.parametrize("ending", ["\n", "\r\n", "", "\nanother line\n"])
def test_a_pipe_sends_the_password_as_its_first_line(engine, home, ending):
    stdin = ADMIN_PASSWORD + ending

    signed_in = _piped(home, "login", "--url", engine, "-u", "admin", stdin=stdin)
    granted = _piped(home, *REAUTH, stdin=stdin)

    assert signed_in.returncode == 0, signed_in.stderr
    assert granted.returncode == 0, granted.stderr
    assert json.loads(granted.stdout)["grant"]


def test_a_password_given_in_the_arguments_is_used_over_stdin(engine, home):
    given = ["--password", ADMIN_PASSWORD]
    body = json.dumps({"target": "admin", "password": ADMIN_PASSWORD})

    for args in (
        ["login", "--url", engine, "-u", "admin", *given],
        [*REAUTH, *given],
        ["auth", "reauth", "--body", body],
        ["auth", "reauth", "--cli-input-json", json.dumps({"body": json.loads(body)})],
        ["auth", "reauth", "--generate-cli-skeleton"],
    ):
        ran = _piped(home, *args, stdin="not it\n")
        assert ran.returncode == 0, ran.stderr


@pytest.mark.parametrize("args", [["login", "-u", "admin"], REAUTH], ids=["login", "reauth"])
def test_with_no_password_to_read_it_says_how_to_send_one(home, args):
    Store(home).set_value("url", "http://127.0.0.1:9")

    empty = _piped(home, *args)
    code, shown, _ = _typed(home, "--no-input", *args, answer="unused")

    assert empty.returncode == code == 2
    assert "one line on stdin" in empty.stderr
    assert "send it on stdin" in shown
    assert "Traceback" not in empty.stderr + shown


@pytest.mark.parametrize("args", [["login", "--help"], ["auth", "reauth", "--help"]])
def test_the_help_says_to_leave_the_password_out(home, args):
    text = " ".join(_piped(home, *args).stdout.replace("\u2502", " ").split())

    assert "Leave it out to be asked for it" in text


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a folder of any mode")
@pytest.mark.parametrize(
    ("args", "held"),
    [
        (["login", "--url", "http://127.0.0.1:9", "-u", "admin"], "."),
        (["config", "set", "url", "http://127.0.0.1:9"], "."),
        (["config", "configurations", "create", "prod"], "."),
        (["config", "configurations", "activate", "prod"], "."),
        (["config", "configurations", "delete", "prod"], "profile/configurations"),
        (["logout"], "profile/.credentials.lock"),
    ],
    ids=["login", "set", "create", "activate", "delete", "logout"],
)
def test_a_folder_it_cannot_write_is_named_with_the_setting_that_moves_it(
    tmp_path, home, args, held
):
    if held != ".":
        store = Store(home)
        store.set_value("account", "admin")
        store.save_credential(Credential(account="admin", token="tok"))
        store.create_profile("prod")
    locked = tmp_path / held
    mode = locked.stat().st_mode
    locked.chmod(mode & 0o555)
    try:
        ran = _piped(home, *args, stdin="unused\n")
    finally:
        locked.chmod(mode)

    assert ran.returncode == 2, ran.stderr
    assert str(home) in ran.stderr
    assert "DFE_ENGINE_CONFIG_HOME" in ran.stderr
    assert "Traceback" not in ran.stderr
    assert ran.stdout == ""
