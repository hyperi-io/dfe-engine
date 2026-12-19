#  Project:      dfe-engine
#  File:         tests/unit/test_gitops/test_repo_tls.py
#  Purpose:      The deploy repo's HTTPS git handshakes on the forge connection's TLS profile
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Real git over HTTPS on loopback, against a forge whose chain says which TLS profile connected.

A forge on a P-256 chain is refused by a ``cnsa2`` client and taken by ``public-rest`` or
Python's default context, so a clone, ref listing or push that reaches it shows the
handshake ran on Python's default rather than the TLS profile the repo was given.
"""

import contextlib
import ssl
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import NamedTuple
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import pytest
import urllib3.exceptions
from dulwich import porcelain
from dulwich.config import ConfigDict
from dulwich.refs import Ref
from dulwich.repo import Repo
from dulwich.server import DictBackend
from dulwich.web import make_wsgi_chain

from dfe_engine.gitops.repo import GitopsRemoteError, GitopsRepo
from dfe_engine.outbound_tls import PUBLIC_REST, OutboundTls
from tests.support.loopback import stop_server
from tests.support.tls import mint_pki

_CNSA2 = OutboundTls()
_PUBLIC_REST = OutboundTls(exception=PUBLIC_REST)


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return None


class _ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        # A refused handshake closes the client's end mid-request. That is the test.
        return None


class Forge(NamedTuple):
    """A bare deploy repo served over HTTPS on loopback.

    Attributes:
        url: The HTTPS URL the repo is served at.
        bare: The bare repo behind it.
        branch: The branch its one commit is on.
    """

    url: str
    bare: Path
    branch: str

    def head(self) -> str:
        with Repo(str(self.bare)) as repo:
            return repo.refs[Ref(f"refs/heads/{self.branch}".encode())].decode()


def _seed(tmp_path: Path) -> tuple[Path, str]:
    bare = tmp_path / "remote.git"
    porcelain.init(str(bare), bare=True)
    seed = tmp_path / "seed"
    porcelain.init(str(seed))
    (seed / "README").write_text("seed\n", encoding="utf-8")
    porcelain.add(str(seed), paths=[str(seed / "README")])
    porcelain.commit(str(seed), message=b"init", author=b"t <t@t>", committer=b"t <t@t>")
    branch = porcelain.active_branch(str(seed)).decode()
    porcelain.push(str(seed), str(bare), f"refs/heads/{branch}".encode())
    return bare, branch


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bool], Forge]]:
    """Start an HTTPS git server whose chain is P-256 or P-384, with its CA in the system store."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    with contextlib.ExitStack() as stack:

        def start(p256: bool) -> Forge:
            pki_dir = tmp_path / "pki"
            pki_dir.mkdir()
            pki = mint_pki(pki_dir, p256=p256)
            # Both scalo's context and urllib3's default load the system store, which this names.
            monkeypatch.setenv("SSL_CERT_FILE", str(pki.ca_file))
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.minimum_version = ssl.TLSVersion.TLSv1_2
            server_context.load_cert_chain(pki.server_cert, pki.server_key)
            bare, branch = _seed(tmp_path)
            server = make_server(
                "127.0.0.1",
                0,
                make_wsgi_chain(DictBackend({"/": Repo(str(bare))})),
                server_class=_ThreadingServer,
                handler_class=_QuietHandler,
            )
            server.socket = server_context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            stack.callback(stop_server, server, thread)
            return Forge(f"https://127.0.0.1:{server.server_port}/", bare, branch)

        yield start


def _repo(tmp_path: Path, forge: Forge, tls: OutboundTls | None, *, cloned: bool) -> GitopsRepo:
    """A pushing GitopsRepo on ``forge``, cloned over the local path first when ``cloned``."""
    work = tmp_path / "work"
    if cloned:
        porcelain.clone(str(forge.bare), str(work), branch=forge.branch.encode())
    if tls is None:
        return GitopsRepo(local_path=str(work), repo_url=forge.url, branch=forge.branch, push=True)
    return GitopsRepo(
        local_path=str(work), repo_url=forge.url, branch=forge.branch, push=True, tls=tls
    )


def _clone(tmp_path: Path, forge: Forge, tls: OutboundTls | None) -> None:
    _repo(tmp_path, forge, tls, cloned=False).ensure()
    assert (tmp_path / "work" / "README").read_text(encoding="utf-8") == "seed\n"


def _ls_remote(tmp_path: Path, forge: Forge, tls: OutboundTls | None) -> None:
    assert _repo(tmp_path, forge, tls, cloned=False).remote_head() == forge.head()


def _push(tmp_path: Path, forge: Forge, tls: OutboundTls | None) -> None:
    result = _repo(tmp_path, forge, tls, cloned=True).publish({"a.yaml": "a: 1\n"}, "a")
    assert result.pushed is True
    assert forge.head() == result.commit_sha


_OPS = {"clone": _clone, "ls-remote": _ls_remote, "push": _push}


@pytest.mark.parametrize("op", list(_OPS))
@pytest.mark.parametrize(
    ("p256", "tls", "connects"),
    [
        pytest.param(True, None, False, id="p256-default-cnsa2-refused"),
        pytest.param(True, _CNSA2, False, id="p256-cnsa2-refused"),
        pytest.param(True, _PUBLIC_REST, True, id="p256-public-rest-taken"),
        pytest.param(False, _CNSA2, True, id="p384-cnsa2-taken"),
    ],
)
def test_https_git_handshakes_on_the_forge_tls_profile(
    tmp_path: Path,
    forge: Callable[[bool], Forge],
    op: str,
    p256: bool,
    tls: OutboundTls | None,
    connects: bool,
) -> None:
    """Every HTTPS call to the deploy repo takes its TLS profile, never Python's default context."""
    served = forge(p256)
    if connects:
        _OPS[op](tmp_path, served, tls)
        return
    with pytest.raises(GitopsRemoteError, match="SSL"):
        _OPS[op](tmp_path, served, tls)


def test_the_bounded_pool_carries_the_tls_profile_to_every_https_request(
    tmp_path: Path, forge: Callable[[bool], Forge]
) -> None:
    """The fetch builds its client on this pool, as the clone, ref listing and push do."""
    served = forge(True)
    refused = _repo(tmp_path, served, _CNSA2, cloned=False)._bounded_pool(ConfigDict(), 5.0)
    with pytest.raises(urllib3.exceptions.SSLError):
        refused.request("GET", f"{served.url}info/refs?service=git-upload-pack")

    taken = _repo(tmp_path, served, _PUBLIC_REST, cloned=False)._bounded_pool(ConfigDict(), 5.0)
    assert taken.request("GET", f"{served.url}info/refs?service=git-upload-pack").status == 200


def test_a_plain_http_remote_gets_no_context(tmp_path: Path) -> None:
    repo = GitopsRepo(local_path=str(tmp_path / "w"), repo_url="http://127.0.0.1:1/r.git")
    assert "ssl_context" not in repo._bounded_pool(ConfigDict(), 1.0).connection_pool_kw
