#  Project:      dfe-engine
#  File:         tests/support/git_https.py
#  Purpose:      A real git-over-HTTPS server on loopback, on a P-256 or P-384 chain
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""dulwich's own smart-HTTP git server behind TLS on loopback.

A P-256 chain is refused by a ``cnsa2`` client and taken by ``public-rest`` or Python's
default context, so whether a git client reaches the server shows which TLS profile it
handshook on. A P-384 chain is taken by ``cnsa2``.
"""

import contextlib
import ssl
import threading
from collections.abc import Generator
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import pytest
from dulwich.repo import Repo
from dulwich.server import DictBackend
from dulwich.web import make_wsgi_chain

from tests.support.loopback import stop_server
from tests.support.tls import mint_pki


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return None


class _ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        # A refused handshake closes the client's end mid-request. That is the test.
        return None


@contextlib.contextmanager
def https_git_server(
    repo: Path, pki_dir: Path, monkeypatch: pytest.MonkeyPatch, *, p256: bool
) -> Generator[str]:
    """Serve ``repo`` over HTTPS on loopback, and yield its URL.

    The CA goes in ``SSL_CERT_FILE``, the system store both scalo's context and urllib3's
    default load, and the proxy variables are cleared so loopback goes direct.

    Args:
        repo: The repo to serve.
        pki_dir: An empty directory for the throwaway CA and server certificate.
        monkeypatch: Sets and clears the environment for the test.
        p256: Serve a P-256 chain, where the default is P-384.
    """
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    pki = mint_pki(pki_dir, p256=p256)
    monkeypatch.setenv("SSL_CERT_FILE", str(pki.ca_file))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.minimum_version = ssl.TLSVersion.TLSv1_2
    server_context.load_cert_chain(pki.server_cert, pki.server_key)
    server = make_server(
        "127.0.0.1",
        0,
        make_wsgi_chain(DictBackend({"/": Repo(str(repo))})),
        server_class=_ThreadingServer,
        handler_class=_QuietHandler,
    )
    server.socket = server_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.server_port}/"
    finally:
        stop_server(server, thread)
