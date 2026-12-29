#  Project:      dfe-engine
#  File:         tests/support/webhook.py
#  Purpose:      An HTTP listener standing in for an alert destination
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A real HTTP server a test points an Apprise ``json://`` URL at."""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest


def _host_address() -> str:
    """The address this host routes from, found with a UDP connect that sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            pytest.skip("this host has no route off loopback")
        return probe.getsockname()[0]


class Webhook:
    """Answers each POST with ``status`` and keeps what it accepted.

    Attributes:
        status: The HTTP status each POST is answered with.
        asked: How many POSTs arrived.
        bodies: The body of each POST answered 200.
    """

    def __init__(self) -> None:
        self.status = 200
        self.asked = 0
        self.bodies: list[dict] = []
        hook = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                hook.asked += 1
                if hook.status == 200:
                    hook.bodies.append(body)
                self.send_response(hook.status)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        # The alert channel guard refuses loopback, so listen on the host's own address.
        self.host = _host_address()
        self._server = HTTPServer((self.host, 0), Handler)
        self.url = f"json://{self.host}:{self._server.server_port}/hook"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Webhook:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
