#  Project:      dfe-engine
#  File:         tests/unit/test_storage/test_http_download.py
#  Purpose:      How a download over HTTP is retried, authorised and refused
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A local server that fails in the ways an artefact server does."""

import base64
import threading
import traceback
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from scalo.logger import logger

from dfe_engine.storage.backends import HTTPStorageBackend, StorageError, get_storage_backend


@contextmanager
def _serving(answers: list[str]) -> Generator[tuple[str, list[str]]]:
    """Serve each answer in turn, giving the base URL and the Authorization each request sent."""
    asked: list[str] = []
    left = list(answers)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.headers.get("Authorization", ""))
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


@pytest.mark.parametrize(
    ("base", "path", "given", "sent"),
    [
        ("bob:hunter2@", "template.zip", {}, "bob:hunter2"),
        ("", "http://bob:hunter2@{host}/template.zip", {}, "bob:hunter2"),
        (
            "bob:hunter2@",
            "template.zip",
            {"username": "alice", "password": "swordfish"},
            "alice:swordfish",
        ),
        ("bob:hunter2@", "http://{host}/template.zip", {}, None),
    ],
    ids=["base_url", "absolute_path", "given_pair_wins", "absolute_path_without_a_pair"],
)
def test_url_credentials_are_sent_and_left_out_of_the_error(tmp_path, base, path, given, sent):
    with _serving(["404"]) as (url, asked):
        host = url.removeprefix("http://")
        backend = HTTPStorageBackend(f"http://{base}{host}", **given)
        with pytest.raises(StorageError, match="404") as refused:
            backend.download(path.format(host=host), str(tmp_path / "template.zip"))

    expected = "" if sent is None else f"Basic {base64.b64encode(sent.encode()).decode()}"
    assert asked == [expected]
    told = "".join(traceback.format_exception(refused.value)) + str(refused.value.cause)
    assert "hunter2" not in told
    assert "hunter2" not in backend.base_url


@pytest.mark.parametrize("scheme", ["https", "HTTPS"])
def test_a_url_picks_the_http_backend_and_its_credentials_stay_out_of_the_log(scheme):
    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG", format="{message} {extra}")
    try:
        backend = get_storage_backend(f"{scheme}://bob:hunter2@storage.example/repo")
    finally:
        logger.remove(sink)

    assert isinstance(backend, HTTPStorageBackend)
    assert lines
    assert "hunter2" not in "".join(lines)


@pytest.mark.parametrize("malformed", ["base_url", "remote_path"])
def test_a_malformed_url_is_a_storage_error_that_quotes_none_of_it(tmp_path, malformed):
    bad = "http://bob:hunter2/x@storage.example"
    with pytest.raises(StorageError, match="malformed") as refused:
        if malformed == "base_url":
            HTTPStorageBackend(bad)
        else:
            HTTPStorageBackend("http://storage.example").download(bad, str(tmp_path / "a.zip"))

    assert "hunter2" not in "".join(traceback.format_exception(refused.value))


@pytest.mark.parametrize("dest", ["file/template.zip", "", "nul\0.zip"])
def test_a_destination_that_cannot_be_written_is_a_storage_error(tmp_path, monkeypatch, dest):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "file").write_bytes(b"in the way")

    with _serving(["whole"]) as (url, _), pytest.raises(StorageError, match="Failed to download"):
        HTTPStorageBackend(url).download("template.zip", dest)

    assert [entry.name for entry in tmp_path.iterdir()] == ["file"]
