#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_api_tls_listener.py
#  Purpose:      The API port serves HTTPS on scalo's server context when settings name a cert
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The API listener's TLS, from the engine's own settings through a real uvicorn server.

Each case loads ``api.tls`` from the environment a deployment sets, builds the daemon's
``server_config`` from it and talks to the server over loopback.
"""

import socket
import ssl

import pytest
from cryptography import x509
from fastapi import FastAPI
from pydantic import ValidationError
from scalo.metrics import create_metrics

from dfe_engine.api.server import server_config
from dfe_engine.settings import ApiTlsSettings, load_settings
from tests.support.tls import ThrowawayPki, mint_pki
from tests.support.uvicorn_access import running_server, serve_once


def _ping_app() -> FastAPI:
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    return app


@pytest.fixture
def pki(tmp_path) -> ThrowawayPki:
    return mint_pki(tmp_path)


def _loaded_tls(monkeypatch, env: dict[str, str]) -> ApiTlsSettings:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return load_settings().api.tls


def _get_ping(port: int, client: ssl.SSLContext) -> tuple[str, str] | None:
    """GET /ping over TLS.

    Returns:
        The TLS version and the status line, or None when the server refused the client.
    """
    request = b"GET /ping HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
    try:
        with (
            socket.create_connection(("127.0.0.1", port), timeout=10.0) as raw,
            client.wrap_socket(raw, server_hostname="localhost") as tls,
        ):
            tls.sendall(request)
            response = b""
            while chunk := tls.recv(4096):
                response += chunk
            version = str(tls.version())
    except OSError:
        return None
    if not response:
        return None
    return version, response.split(b"\r\n", 1)[0].decode()


@pytest.mark.parametrize(
    ("profile", "client_auth", "client_groups", "client_cert", "served"),
    [
        ("cnsa2", "none", None, False, True),
        # cnsa2 offers no P-256 group, so a client with only P-256 is refused.
        ("cnsa2", "none", "prime256v1", False, False),
        ("cnsa2", "required", None, False, False),
        ("cnsa2", "required", None, True, True),
        ("cnsa2", "optional", None, False, True),
    ],
)
def test_the_listener_serves_on_the_settings_profile_and_client_auth(
    monkeypatch, pki, profile, client_auth, client_groups, client_cert, served
):
    tls = _loaded_tls(
        monkeypatch,
        {
            "DFE_ENGINE_API_TLS_PROFILE": profile,
            "DFE_ENGINE_API_TLS_CERT_FILE": str(pki.server_cert),
            "DFE_ENGINE_API_TLS_KEY_FILE": str(pki.server_key),
            "DFE_ENGINE_API_TLS_CA_FILES": str(pki.ca_file),
            "DFE_ENGINE_API_TLS_CLIENT_AUTH": client_auth,
        },
    )
    client = ssl.create_default_context(cafile=str(pki.ca_file))
    client.minimum_version = ssl.TLSVersion.TLSv1_3
    if client_groups:
        client.set_groups(client_groups)
    if client_cert:
        client.load_cert_chain(pki.client_cert, pki.client_key)

    with running_server(
        lambda port: server_config(_ping_app(), host="127.0.0.1", port=port, tls=tls)
    ) as port:
        answer = _get_ping(port, client)

    assert answer == (("TLSv1.3", "HTTP/1.1 200 OK") if served else None)


def test_the_listener_reports_when_its_certificate_expires(pki):
    tls = ApiTlsSettings(cert_file=str(pki.server_cert), key_file=str(pki.server_key))
    metrics = create_metrics("engine-tls-expiry", backend="prometheus")

    server_config(_ping_app(), host="127.0.0.1", port=0, tls=tls, metrics=metrics).load()

    leaf = x509.load_pem_x509_certificate(pki.server_cert.read_bytes())
    expiry = leaf.not_valid_after_utc.timestamp()
    rows = metrics.get_metrics_text().splitlines()
    (row,) = [row for row in rows if row.startswith("tls_certificate_expiry_timestamp_seconds{")]
    assert 'listener="api"' in row
    assert 'certificate="server"' in row
    assert float(row.split()[-1]) == expiry


def test_no_certificate_serves_plain_http(monkeypatch):
    tls = _loaded_tls(monkeypatch, {})

    config = server_config(_ping_app(), host="127.0.0.1", port=0, tls=tls)
    assert config.is_ssl is False
    status = serve_once(
        lambda port: server_config(_ping_app(), host="127.0.0.1", port=port, tls=tls), "/ping"
    )
    assert status == 200


def test_an_unreadable_certificate_stops_the_listener_starting(tmp_path):
    tls = ApiTlsSettings(
        cert_file=str(tmp_path / "missing.crt"), key_file=str(tmp_path / "missing.key")
    )
    config = server_config(_ping_app(), host="127.0.0.1", port=0, tls=tls)

    with pytest.raises(FileNotFoundError):
        config.load()


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"DFE_ENGINE_API_TLS_CERT_FILE": "/tls/tls.crt"}, "both cert_file and key_file"),
        ({"DFE_ENGINE_API_TLS_KEY_FILE": "/tls/tls.key"}, "both cert_file and key_file"),
        (
            {
                "DFE_ENGINE_API_TLS_CERT_FILE": "/tls/tls.crt",
                "DFE_ENGINE_API_TLS_KEY_FILE": "/tls/tls.key",
                "DFE_ENGINE_API_TLS_CLIENT_AUTH": "required",
            },
            "needs cert_file, key_file and ca_files",
        ),
        (
            {"DFE_ENGINE_API_TLS_CLIENT_AUTH": "optional", "DFE_ENGINE_API_TLS_CA_FILES": "/ca"},
            "needs cert_file, key_file and ca_files",
        ),
        ({"DFE_ENGINE_API_TLS_CLIENT_AUTH": "sometimes"}, "api.tls.client_auth"),
        ({"DFE_ENGINE_API_TLS_PROFILE": "weak"}, "api.tls.profile"),
        ({"DFE_ENGINE_API_TLS_PROFILE": "standard"}, "retired"),
        ({"DFE_ENGINE_API_TLS_PROFILE": "public-web"}, "api.tls.profile"),
    ],
)
def test_listener_tls_settings_no_listener_can_honour_fail_the_load(monkeypatch, env, message):
    with pytest.raises(ValidationError, match=message):
        _loaded_tls(monkeypatch, env)
