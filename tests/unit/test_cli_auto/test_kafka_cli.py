"""Tests for `dfe kafka client-config` - the tool-config emission command."""

import json
import os
import tempfile

import pytest
from typer.testing import CliRunner

from dfe_engine.cli.auto.app import build_cli
from dfe_engine.cli.auto.kafka import _write_600


@pytest.fixture(scope="module")
def run():
    """Run ``dfe kafka client-config <args>`` through a CLI built from an empty spec."""
    cli = build_cli({"paths": {}})

    def invoke(*args: str):
        argv = ["kafka", "client-config", *args]
        return CliRunner().invoke(cli.app(argv), argv)

    return invoke


def test_properties_to_stdout(run):
    r = run(
        "--provider",
        "redpanda",
        "--bootstrap",
        "redpanda:9093",
        "--username",
        "svc",
        "--password",
        "pw",
    )
    assert r.exit_code == 0, r.output
    assert "bootstrap.servers=redpanda:9093" in r.stdout
    assert "sasl.mechanisms=SCRAM-SHA-512" in r.stdout
    assert "sasl.username=svc" in r.stdout


@pytest.mark.parametrize("tool", ["kcat", "kafbat"])
def test_out_writes_0600(run, tmp_path, tool):
    out = tmp_path / "client.conf"
    r = run(
        "--provider",
        "redpanda",
        "--bootstrap",
        "b:9093",
        "--username",
        "u",
        "--password",
        "p",
        "--tool",
        tool,
        "--out",
        str(out),
    )
    assert r.exit_code == 0, r.output
    assert r.stdout == ""
    body = out.read_text(encoding="utf-8")
    assert "b:9093" in (json.loads(body)["bootstrapServers"] if tool == "kafbat" else body)
    assert oct(out.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("existing", [False, True])
def test_the_file_is_0600_before_the_body_reaches_it(tmp_path, existing):
    out = tmp_path / "kcat.conf"
    before = os.umask(0o022)
    try:
        if existing:
            out.write_text("old")
        # A lone surrogate fails the write part way, so the mode left is the mode
        # the file had while it was being written.
        with pytest.raises(UnicodeEncodeError):
            _write_600("\udcff", str(out))
    finally:
        os.umask(before)
    assert oct(out.stat().st_mode & 0o777) == "0o600"


def test_eval_exports_kcat_config(run, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    r = run(
        "--provider",
        "confluent-cloud",
        "--bootstrap",
        "b:9092",
        "--username",
        "k",
        "--password",
        "s",
        "--eval",
    )
    assert r.exit_code == 0, r.output
    assert r.stdout.startswith("export KCAT_CONFIG=")
