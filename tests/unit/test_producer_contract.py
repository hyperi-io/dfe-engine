#  Project:      dfe-engine
#  File:         tests/unit/test_producer_contract.py
#  Purpose:      Tests for how the cross-repo contract tests find what a producer ships
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""How the cross-repo contract tests find what a producer ships.

A checkout wins, an unreadable contract fails in CI and skips elsewhere, a token stays on
GitHub, and every pin is a release.
The last test reads GitHub and warns when a producer has released a change to a file the
engine still pins at an older release.
"""

import contextlib
import http.server
import re
import threading
from collections.abc import Callable

import pytest

from tests.support import producer_contract
from tests.support.loopback import stop_server
from tests.support.producer_contract import (
    PRODUCERS,
    SCALO_RS,
    ContractPinWarning,
    Producer,
    check_pin,
    fetch_at,
    in_ci,
    producer_file,
)

# Nothing listens on the discard port, so a fetch fails at once without leaving the host.
_UNREACHABLE = "http://127.0.0.1:9"
_CEL = SCALO_RS.files[0]
_PUBLIC = Producer(repo="public-probe", ref="v0.0.0", dir_env="PUBLIC_PROBE_DIR", files=(_CEL,))


@pytest.fixture
def no_checkout_named(monkeypatch):
    for producer in (SCALO_RS, _PUBLIC):
        monkeypatch.delenv(producer.dir_env, raising=False)
    # One refused connection says as much as three, without the backoff between them.
    monkeypatch.setattr(producer_contract, "_ATTEMPTS", 1)


@pytest.fixture
def outside_ci(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.fixture
def in_a_ci_run(monkeypatch, outside_ci):
    monkeypatch.setenv("CI", "true")


@pytest.fixture
def local_server():
    """Start a server on a free local port answering every GET with one status.

    Yields a function taking the status, or a function of the request's
    ``Authorization`` header that picks it, and the body. It returns the base URL plus
    the ``Authorization`` header each request carried.
    """
    servers: list[tuple[http.server.HTTPServer, threading.Thread]] = []

    def start(
        status: int | Callable[[str | None], int], body: bytes = b""
    ) -> tuple[str, list[str | None]]:
        seen: list[str | None] = []

        class _Answer(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                authorization = self.headers.get("Authorization")
                seen.append(authorization)
                self.send_response(status if isinstance(status, int) else status(authorization))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), _Answer)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}", seen

    yield start
    with contextlib.ExitStack() as stack:
        for server, thread in servers:
            stack.callback(stop_server, server, thread)


def _write(root, body: bytes):
    copy = root / _CEL
    copy.parent.mkdir(parents=True)
    copy.write_bytes(body)
    return copy


@pytest.mark.usefixtures("no_checkout_named")
def test_a_checkout_beside_this_one_wins_over_the_pin(tmp_path):
    copy = _write(tmp_path / "scalo-rs", b"uncommitted")
    found = producer_file(SCALO_RS, _CEL, checkouts=tmp_path, base_url=_UNREACHABLE)
    assert found.data == b"uncommitted"
    assert found.origin == str(copy)


def test_the_named_checkout_wins_over_the_one_beside_this_one(tmp_path, monkeypatch):
    _write(tmp_path / "scalo-rs", b"beside")
    _write(tmp_path / "elsewhere", b"named")
    monkeypatch.setenv(SCALO_RS.dir_env, str(tmp_path / "elsewhere"))
    found = producer_file(SCALO_RS, _CEL, checkouts=tmp_path, base_url=_UNREACHABLE)
    assert found.data == b"named"


@pytest.mark.usefixtures("no_checkout_named", "outside_ci")
@pytest.mark.parametrize(
    ("name", "value"), [("CI", "true"), ("CI", "1"), ("GITHUB_ACTIONS", "true")]
)
def test_an_unreadable_contract_fails_in_ci(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(pytest.fail.Exception, match=r"scalo-rs@v\S+ \S+ could not be read"):
        producer_file(SCALO_RS, _CEL, checkouts=tmp_path, base_url=_UNREACHABLE)


@pytest.mark.usefixtures("no_checkout_named", "outside_ci")
@pytest.mark.parametrize("value", ["", "false", "0"])
def test_an_unreadable_contract_skips_outside_ci(tmp_path, monkeypatch, value):
    monkeypatch.setenv("CI", value)
    assert not in_ci()
    with pytest.raises(pytest.skip.Exception, match="SCALO_RS_DIR"):
        producer_file(SCALO_RS, _CEL, checkouts=tmp_path, base_url=_UNREACHABLE)


@pytest.mark.usefixtures("no_checkout_named", "in_a_ci_run")
def test_a_public_producer_github_hides_still_fails_in_ci(tmp_path, local_server):
    base_url, _ = local_server(404)
    with pytest.raises(pytest.fail.Exception, match=r"public-probe@v0\.0\.0 .* HTTP 404"):
        producer_file(_PUBLIC, _CEL, checkouts=tmp_path, base_url=base_url)


def test_a_token_is_never_sent_off_github(monkeypatch, local_server):
    base_url, seen = local_server(200, b"served")
    monkeypatch.setenv("GITHUB_TOKEN", "held-for-github")
    assert fetch_at("scalo-rs", "v0.0.0-token-probe", _CEL, base_url) == b"served"
    assert seen == [None]


@pytest.mark.parametrize(
    ("with_token", "without_token", "served", "sent"),
    [
        pytest.param(200, 404, True, ["Bearer stale"], id="an-accepted-token-reads-once"),
        pytest.param(401, 200, True, ["Bearer stale", None], id="the-api-turns-it-away"),
        pytest.param(404, 200, True, ["Bearer stale", None], id="raw-hides-the-file"),
        pytest.param(404, 404, False, ["Bearer stale", None], id="a-missing-file-stays-missing"),
        pytest.param(403, 200, False, ["Bearer stale"], id="a-forbidden-read-is-not-retried"),
    ],
)
def test_a_token_github_turns_away_is_dropped_for_one_more_read(
    monkeypatch, local_server, with_token, without_token, served, sent
):
    base_url, seen = local_server(
        lambda authorization: with_token if authorization else without_token, b"served"
    )
    monkeypatch.setattr(producer_contract, "RAW_BASE", base_url)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "stale")
    ref = f"v0.0.0-stale-token-{with_token}-{without_token}"
    if served:
        assert fetch_at("scalo-rs", ref, _CEL, base_url) == b"served"
    else:
        with pytest.raises(producer_contract.ContractUnreadableError):
            fetch_at("scalo-rs", ref, _CEL, base_url)
    assert seen == sent


@pytest.mark.parametrize(
    ("raw_status", "asks_api"),
    [
        pytest.param(503, True, id="raw-is-down"),
        pytest.param(429, True, id="raw-limits-us"),
        pytest.param(404, False, id="no-such-file"),
    ],
)
def test_the_api_serves_a_file_while_the_raw_server_is_down(
    monkeypatch, local_server, raw_status, asks_api
):
    raw, _ = local_server(raw_status)
    api, asked = local_server(200, b"served")
    monkeypatch.setattr(producer_contract, "RAW_BASE", raw)
    monkeypatch.setattr(producer_contract, "API_BASE", api)
    monkeypatch.setattr(producer_contract, "_ATTEMPTS", 1)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    ref = f"v0.0.0-raw-{raw_status}"
    if asks_api:
        assert fetch_at("scalo-rs", ref, _CEL, raw) == b"served"
    else:
        with pytest.raises(producer_contract.ContractUnreadableError):
            fetch_at("scalo-rs", ref, _CEL, raw)
    assert asked == [None] * asks_api


def test_a_file_the_producer_does_not_declare_is_refused():
    with pytest.raises(ValueError, match=r"does not declare 'src/lib\.rs'"):
        producer_file(SCALO_RS, "src/lib.rs")


@pytest.mark.parametrize("producer", PRODUCERS, ids=lambda producer: producer.repo)
def test_every_pin_is_a_release_tag(producer: Producer):
    # A branch compares against whatever merged last, which is no pin at all. A
    # candidate tag is immutable, so a lockstep change can pin the producer's rc.
    assert re.fullmatch(r"v\d+\.\d+\.\d+(-rc\.\d+)?", producer.ref), (
        f"{producer.repo} is pinned to {producer.ref!r}, not a release tag"
    )


@pytest.mark.usefixtures("in_a_ci_run")
def test_a_public_pin_check_that_cannot_run_warns_in_ci(local_server):
    base_url, _ = local_server(404)
    with pytest.warns(ContractPinWarning, match="public-probe's pin v0.0.0 could not be checked"):
        check_pin(_PUBLIC, api_base=base_url, base_url=base_url)


@pytest.mark.parametrize(
    ("pin", "reads"),
    [
        pytest.param("v1.0.0-rc.1", 1, id="a-candidate-ahead-of-the-release-is-current"),
        pytest.param("v0.10.0", 1, id="a-later-minor-sorts-numerically"),
        pytest.param("v0.9.0", 1, id="the-release-itself-is-current"),
        pytest.param("v0.9.0-rc.2", 3, id="the-release-of-the-pinned-candidate-is-newer"),
        pytest.param("v0.8.9", 3, id="an-older-release-is-compared"),
    ],
)
def test_only_a_release_newer_than_the_pin_is_compared(local_server, pin, reads):
    base_url, seen = local_server(200, b'{"tag_name": "v0.9.0"}')
    producer = Producer(repo="order-probe", ref=pin, dir_env="ORDER_PROBE_DIR", files=(_CEL,))
    check_pin(producer, api_base=base_url, base_url=base_url)
    assert len(seen) == reads


@pytest.mark.parametrize("producer", PRODUCERS, ids=lambda producer: producer.repo)
def test_a_pin_behind_a_contract_change_is_reported(producer: Producer):
    check_pin(producer)
