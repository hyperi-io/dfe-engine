#  Project:      dfe-engine
#  File:         tests/support/holding_proxy.py
#  Purpose:      Pass HTTP through to a real server, holding one read until the test lets it go
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""An HTTP proxy that delays one read, so a test sets the order two processes run in."""

import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2

from tests.support.loopback import stop_server

_HOLD_SECONDS = 60
_HOP_HEADERS = {"connection", "content-length", "host", "transfer-encoding"}


class HoldingProxy:
    """Forwards every request to *upstream*, holding the next GET :meth:`hold` names."""

    def __init__(self, upstream: str) -> None:
        self.address = ""
        self.arrived = threading.Event()
        self._go_on = threading.Event()
        self._path: str | None = None
        self._lock = threading.Lock()
        self._upstream = upstream

    def hold(self, path: str) -> None:
        """Hold the next GET whose path ends in *path*, until :meth:`release`."""
        self.arrived.clear()
        self._go_on.clear()
        self._path = path

    def release(self) -> None:
        """Let the held read go on to the server."""
        self._go_on.set()

    def forward(self, method: str, path: str, headers: dict[str, str], body: bytes):
        """Send one request on, once it is not held."""
        # One of two reads arriving together is held.
        with self._lock:
            held = method == "GET" and self._path is not None and path.endswith(self._path)
            if held:
                self._path = None
        if held:
            self.arrived.set()
            self._go_on.wait(timeout=_HOLD_SECONDS)
        return httpx2.request(
            method, f"{self._upstream}{path}", headers=headers, content=body, timeout=30
        )


def _handler(proxy: HoldingProxy) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _pass_on(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            sent = {k: v for k, v in self.headers.items() if k.lower() not in _HOP_HEADERS}
            reply = proxy.forward(self.command, self.path, sent, body)
            self.send_response(reply.status_code)
            self.send_header("Content-Type", reply.headers.get("Content-Type", "text/plain"))
            if reply.status_code != 204:
                self.send_header("Content-Length", str(len(reply.content)))
            self.end_headers()
            self.wfile.write(reply.content)

        do_GET = do_POST = do_PUT = do_DELETE = do_LIST = _pass_on  # noqa: N815  # http.server looks these names up

        def log_message(self, format: str, *args: object) -> None:
            """Say nothing: a line per request would bury the test's own output."""

    return Handler


@contextmanager
def holding_proxy(upstream: str) -> Generator[HoldingProxy]:
    """A running :class:`HoldingProxy` in front of *upstream*."""
    proxy = HoldingProxy(upstream)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(proxy))
    server.daemon_threads = True
    proxy.address = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield proxy
    finally:
        proxy.release()
        stop_server(server, thread)
