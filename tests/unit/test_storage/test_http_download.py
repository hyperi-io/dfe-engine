#  Project:      dfe-engine
#  File:         tests/unit/test_storage/test_http_download.py
#  Purpose:      A download over HTTP is retried, and leaves a whole file or the old one
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A local server that fails in the ways an artefact server does."""

import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dfe_engine.storage.backends import HTTPStorageBackend, StorageError


@contextmanager
def _serving(answers: list[str]) -> Generator[tuple[str, list[str]]]:
    """Serve each answer in turn, giving the base URL and the paths asked for."""
    asked: list[str] = []
    left = list(answers)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            answer = left.pop(0)
            if answer in ("whole", "cut"):
                self.send_response(200)
                # A cut answer promises more than it sends before the connection closes.
                self.send_header("Content-Length", "8" if answer == "whole" else "100")
                self.end_headers()
                self.wfile.write(b"template" if answer == "whole" else b"temp")
            else:
                self.send_error(int(answer))

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", asked
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("answers", "left", "asked_times"),
    [
        pytest.param(["503", "whole"], b"template", 2, id="a_busy_server_is_asked_again"),
        pytest.param(["cut", "whole"], b"template", 2, id="a_dropped_connection_is_tried_again"),
        pytest.param(["cut"] * 4, b"old", 4, id="never_whole_keeps_the_old_file"),
        pytest.param(["404"], b"old", 1, id="a_missing_file_is_asked_for_once"),
    ],
)
def test_a_download_leaves_a_whole_file_or_the_old_one(tmp_path, answers, left, asked_times):
    dest = tmp_path / "template.zip"
    dest.write_bytes(b"old")

    with _serving(answers) as (url, asked):
        backend = HTTPStorageBackend(url)
        if left == b"old":
            with pytest.raises(StorageError):
                backend.download("template.zip", str(dest))
        else:
            backend.download("template.zip", str(dest))

    assert dest.read_bytes() == left
    assert len(asked) == asked_times
    assert list(tmp_path.iterdir()) == [dest]
