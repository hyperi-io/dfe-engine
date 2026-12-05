#  Project:      dfe-engine
#  File:         tests/support/releases_endpoint.py
#  Purpose:      A loopback releases endpoint that records every release check it is sent
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A real HTTP server answering the release check the way the releases endpoint does.

It accepts ``POST /api/v1/check`` and keeps each JSON body, so a test sees which product
and version arrived and whether any did.
"""

import json
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class ReleasesEndpoint:
    """The checks a loopback releases endpoint received."""

    url: str = ""
    checks: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, body: dict[str, Any]) -> None:
        with self._lock:
            self.checks.append(body)

    def received(self) -> dict[str, str]:
        """Product to the version it reported, for every check so far."""
        with self._lock:
            return {check["product"]: check["current_version"] for check in self.checks}


def _handler(endpoint: ReleasesEndpoint) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            endpoint.record(json.loads(self.rfile.read(length)))
            body = json.dumps({"latest_version": "0.0.0", "update_available": False}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


@contextmanager
def serve_releases() -> Generator[ReleasesEndpoint]:
    """Run the endpoint on a loopback port for the length of the block."""
    endpoint = ReleasesEndpoint()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(endpoint))
    endpoint.url = f"http://127.0.0.1:{server.server_address[1]}/api/v1/check"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield endpoint
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
