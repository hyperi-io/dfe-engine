#  Project:      dfe-engine
#  File:         tests/gitcrud/test_forge.py
#  Purpose:      Forge PR interface - real REST against a local HTTP server
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Forge providers open a real PR over HTTP (no mocks: a real local server).

A stdlib ``http.server`` on localhost stands in for Forgejo/GitHub/GitLab so the
provider's method, path, headers and JSON body are asserted against a real socket
round-trip, and the response is really parsed.
"""

import base64
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from scalo.crypto import CryptoProfile, TlsException

from dfe_engine.gitcrud import forge as forge_module
from dfe_engine.gitcrud.forge import (
    ForgeError,
    ForgejoForge,
    GitHubForge,
    GitLabForge,
    _RestForge,
    _split_repo_url,
    build_forge,
)
from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.settings import GitopsSettings
from tests.support.loopback import stop_server


@dataclass
class _Captured:
    method: str = ""
    path: str = ""
    paths: list = field(default_factory=list)
    headers: dict = field(default_factory=dict)
    body: dict = field(default_factory=dict)


@dataclass
class _Server:
    base_url: str
    captured: _Captured
    httpd: ThreadingHTTPServer
    thread: threading.Thread

    def stop(self) -> None:
        stop_server(self.httpd, self.thread)


def _start_server(status: int = 201, response: dict | list | Callable | None = None) -> _Server:
    """Serve *response*, or what it answers for each request's path and headers."""
    captured = _Captured()
    payload = response if response is not None else {"number": 7, "html_url": "http://forge/pr/7"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b"{}"
            captured.body = json.loads(raw or b"{}")
            self._answer()

        def do_GET(self):
            self._answer()

        def _answer(self):
            captured.method = self.command
            captured.path = self.path
            captured.headers = {k.lower(): v for k, v in self.headers.items()}
            captured.paths.append(self.path)
            answer = payload(self.path, captured.headers) if callable(payload) else payload
            body = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    return _Server(base_url=f"http://{host}:{port}", captured=captured, httpd=httpd, thread=thread)


@pytest.fixture
def server():
    srv = _start_server()
    yield srv
    srv.stop()


class TestForgejo:
    def test_open_pull_request_posts_and_parses(self, server):
        forge = ForgejoForge(api_base=server.base_url, owner="acme", repo="deploy", token="TKN")
        pr = forge.open_pull_request(
            head="dfe/helmvars/x/abc", base="main", title="cfg(x): set", body="why"
        )
        assert pr.number == 7
        assert pr.url == "http://forge/pr/7"
        assert pr.branch == "dfe/helmvars/x/abc"
        cap = server.captured
        assert cap.method == "POST"
        assert cap.path == "/api/v1/repos/acme/deploy/pulls"
        assert cap.headers["authorization"] == "token TKN"
        assert cap.body == {
            "head": "dfe/helmvars/x/abc",
            "base": "main",
            "title": "cfg(x): set",
            "body": "why",
        }

    def test_a_username_sends_basic_auth(self, server):
        # The chart hands the engine the push user's password, which the token scheme rejects.
        forge = ForgejoForge(
            api_base=server.base_url, owner="acme", repo="deploy", token="PW", username="dfe-admin"
        )
        forge.open_pull_request(head="h", base="main", title="t", body="b")
        expected = base64.b64encode(b"dfe-admin:PW").decode()
        assert server.captured.headers["authorization"] == f"Basic {expected}"

    @pytest.mark.parametrize(
        ("status", "response", "leaked"),
        [
            (422, {"message": "branch exists"}, None),
            (401, {"message": "access token does not exist [sha: s3cret-value]"}, "s3cret-value"),
        ],
    )
    def test_error_status_raises_forge_error_without_the_secret(self, status, response, leaked):
        srv = _start_server(status=status, response=response)
        try:
            forge = ForgejoForge(api_base=srv.base_url, owner="a", repo="b", token="s3cret-value")
            with pytest.raises(ForgeError) as info:
                forge.open_pull_request(head="h", base="main", title="t", body="b")
            assert str(status) in str(info.value)
            assert "s3cret-value" not in str(info.value)
            if leaked:
                assert "[redacted]" in str(info.value)
        finally:
            srv.stop()


class TestGitHub:
    def test_github_path_and_bearer(self, server):
        forge = GitHubForge(api_base=server.base_url, owner="acme", repo="deploy", token="GH")
        pr = forge.open_pull_request(head="h", base="main", title="t", body="b")
        assert pr.number == 7
        cap = server.captured
        assert cap.path == "/repos/acme/deploy/pulls"
        assert cap.headers["authorization"] == "Bearer GH"
        assert cap.headers["accept"] == "application/vnd.github+json"
        assert cap.body["head"] == "h"


class TestGitLab:
    def test_gitlab_merge_request_shape(self):
        srv = _start_server(status=201, response={"iid": 3, "web_url": "http://gl/mr/3"})
        try:
            forge = GitLabForge(api_base=srv.base_url, owner="grp/sub", repo="deploy", token="GL")
            pr = forge.open_pull_request(head="h", base="main", title="t", body="desc")
            assert pr.number == 3
            assert pr.url == "http://gl/mr/3"
            cap = srv.captured
            # owner/repo is URL-encoded into the project id
            assert cap.path == "/api/v4/projects/grp%2Fsub%2Fdeploy/merge_requests"
            assert cap.headers["private-token"] == "GL"
            assert cap.body == {
                "source_branch": "h",
                "target_branch": "main",
                "title": "t",
                "description": "desc",
            }
        finally:
            srv.stop()


_BRANCH = "dfe/governance/gov_settings-hunts/abc"
_OPEN_PR = {
    "number": 7,
    "state": "open",
    "html_url": "http://forge/pr/7",
    "head": {"ref": _BRANCH, "repo_id": 1},
    "base": {"ref": "main", "repo_id": 1},
}
_OTHER_PR = _OPEN_PR | {"html_url": "http://forge/pr/6", "head": {"ref": "other", "repo_id": 1}}
_FORK_PR = _OPEN_PR | {"html_url": "http://forge/pr/8", "head": {"ref": _BRANCH, "repo_id": 2}}
_OPEN_MR = {
    "iid": 3,
    "state": "opened",
    "web_url": "http://gl/mr/3",
    "source_project_id": 1,
    "target_project_id": 1,
}
_SHUT_PR = _OPEN_PR | {"number": 2, "state": "closed", "html_url": "http://forge/pr/2"}
_LOCKED_MR = _OPEN_MR | {"state": "locked"}
_SHUT_MR = _OPEN_MR | {"iid": 2, "state": "closed", "web_url": "http://gl/mr/2"}
_MERGED_MR = _SHUT_MR | {"state": "merged"}
_FORK_MR = _OPEN_MR | {"source_project_id": 2}
_FORGEJO_PATH = "/api/v1/repos/acme/deploy/pulls?state=open&sort=recentupdate&limit=50&page=1"


def _pages(*pages: list) -> Callable:
    """The page a Forgejo list asks for, and an empty one past the last."""

    def answer(path: str, headers: dict) -> list:
        page = int(parse_qs(urlsplit(path).query).get("page", ["1"])[0])
        return pages[page - 1] if page <= len(pages) else []

    return answer


class TestFindOpenPullRequest:
    """The lookup a read makes for a change that waits for review."""

    @pytest.mark.parametrize(
        ("forge_cls", "status", "response", "path", "url"),
        [
            (
                ForgejoForge,
                200,
                [_OTHER_PR, _FORK_PR, _OPEN_PR],
                _FORGEJO_PATH,
                "http://forge/pr/7",
            ),
            (ForgejoForge, 200, [_OTHER_PR, _FORK_PR], _FORGEJO_PATH, None),
            (ForgejoForge, 200, [], _FORGEJO_PATH, None),
            (
                GitHubForge,
                200,
                [_OPEN_PR],
                "/repos/acme/deploy/pulls?state=open&head=acme%3Adfe%2Fgovernance%2F"
                "gov_settings-hunts%2Fabc&base=main",
                "http://forge/pr/7",
            ),
            (GitHubForge, 200, [], None, None),
            (
                GitLabForge,
                200,
                [_OPEN_MR],
                "/api/v4/projects/acme%2Fdeploy/merge_requests?state=opened&source_branch="
                "dfe%2Fgovernance%2Fgov_settings-hunts%2Fabc&target_branch=main",
                "http://gl/mr/3",
            ),
            (GitLabForge, 200, [_FORK_MR], None, None),
            (GitLabForge, 200, [], None, None),
        ],
    )
    def test_finds_only_an_open_one(self, forge_cls, status, response, path, url):
        srv = _start_server(status=status, response=_pages(response))
        try:
            forge = forge_cls(api_base=srv.base_url, owner="acme", repo="deploy", token="TKN")
            found = forge.find_open_pull_request(head=_BRANCH, base="main")
            assert (found.url if found else None) == url
            assert srv.captured.method == "GET"
            sent = srv.captured.headers
            assert "TKN" in sent.get("authorization", sent.get("private-token", ""))
            if path:
                assert srv.captured.paths[0] == path
        finally:
            srv.stop()

    @pytest.mark.parametrize(
        ("forge_cls", "held", "number", "closed"),
        [
            pytest.param(ForgejoForge, [_OPEN_PR], 7, False, id="forgejo_open"),
            pytest.param(ForgejoForge, [_SHUT_PR], 2, True, id="forgejo_closed"),
            pytest.param(ForgejoForge, [_SHUT_PR, _OPEN_PR], 7, False, id="forgejo_opened_again"),
            pytest.param(
                ForgejoForge,
                [_SHUT_PR | {"number": 9}, _OPEN_PR],
                9,
                True,
                id="forgejo_newest_is_closed",
            ),
            pytest.param(ForgejoForge, [], None, False, id="forgejo_none"),
            pytest.param(GitHubForge, [_OPEN_PR], 7, False, id="github_open"),
            pytest.param(GitHubForge, [_SHUT_PR], 2, True, id="github_closed"),
            pytest.param(GitHubForge, [_SHUT_PR, _OPEN_PR], 7, False, id="github_opened_again"),
            pytest.param(
                GitHubForge,
                [_OPEN_PR, _SHUT_PR | {"number": 9}],
                9,
                True,
                id="github_newest_is_closed",
            ),
            pytest.param(GitHubForge, [], None, False, id="github_none"),
            pytest.param(GitLabForge, [_OPEN_MR], 3, False, id="gitlab_open"),
            pytest.param(GitLabForge, [_LOCKED_MR], 3, False, id="gitlab_merging"),
            pytest.param(GitLabForge, [_SHUT_MR], 2, True, id="gitlab_closed"),
            pytest.param(GitLabForge, [_MERGED_MR], 2, True, id="gitlab_merged"),
            pytest.param(GitLabForge, [_SHUT_MR, _OPEN_MR], 3, False, id="gitlab_opened_again"),
            pytest.param(
                GitLabForge,
                [_OPEN_MR, _SHUT_MR | {"iid": 9}],
                9,
                True,
                id="gitlab_newest_is_closed",
            ),
            pytest.param(GitLabForge, [], None, False, id="gitlab_none"),
        ],
    )
    def test_finds_the_open_one_and_else_a_closed_one(self, forge_cls, held, number, closed):
        def answer(path: str, headers: dict) -> list | dict:
            if path.endswith(f"/pulls/main/{quote(_BRANCH, safe='')}"):
                return held[0]
            asked = parse_qs(urlsplit(path).query)
            state = asked.get("state", ["open"])[0]
            if asked.get("page", ["1"]) != ["1"]:
                return []
            return [pr for pr in held if state in ("all", pr["state"])]

        # Forgejo answers 404 for a branch pair that never had a pull request.
        missing = forge_cls is ForgejoForge and not held
        srv = _start_server(status=404 if missing else 200, response=answer if held else [])
        try:
            forge = forge_cls(api_base=srv.base_url, owner="acme", repo="deploy", token="TKN")
            found = forge.find_pull_request(head=_BRANCH, base="main")
        finally:
            srv.stop()

        assert (found and found.number) == number
        assert bool(found and found.closed) is closed

    def test_a_long_history_of_other_pull_requests_is_not_read(self):
        others = _pages(*[[_OTHER_PR | {"state": "closed"}]] * 200)

        def answer(path: str, headers: dict) -> list | dict:
            if "/pulls/main/" in path:
                return _SHUT_PR
            return [] if "state=open" in path else others(path, headers)

        srv = _start_server(status=200, response=answer)
        try:
            forge = ForgejoForge(api_base=srv.base_url, owner="acme", repo="deploy", token="TKN")
            found = forge.find_pull_request(head=_BRANCH, base="main")
            assert found
            assert found.closed
            assert len(srv.captured.paths) == 2
        finally:
            srv.stop()

    def test_forgejo_reads_on_to_a_later_page(self):
        srv = _start_server(status=200, response=_pages([_OTHER_PR], [_FORK_PR], [_OPEN_PR]))
        try:
            forge = ForgejoForge(api_base=srv.base_url, owner="acme", repo="deploy", token="TKN")
            found = forge.find_open_pull_request(head=_BRANCH, base="main")
            assert found
            assert found.url == "http://forge/pr/7"
            assert len(srv.captured.paths) == 3
        finally:
            srv.stop()

    def test_gitlab_asks_for_its_own_project_when_forks_fill_the_answer(self):
        def answer(path: str, headers: dict) -> list:
            return [_OPEN_MR] if "source_project_id=1" in path else [_FORK_MR]

        srv = _start_server(status=200, response=answer)
        try:
            forge = GitLabForge(api_base=srv.base_url, owner="acme", repo="deploy", token="TKN")
            found = forge.find_open_pull_request(head=_BRANCH, base="main")
            assert found
            assert found.url == "http://gl/mr/3"
            assert len(srv.captured.paths) == 2
        finally:
            srv.stop()

    @pytest.mark.parametrize(
        ("own", "left"),
        [
            pytest.param(0.5, None, id="its_own"),
            pytest.param(60, 0.5, id="what_the_caller_has_left"),
            pytest.param(60, 0, id="none_left"),
        ],
    )
    def test_the_time_limit_covers_the_whole_lookup_and_not_one_request(
        self, monkeypatch, own: float, left: float | None
    ):
        # A list that never ends: each page is answered at once, the lookup never is.
        monkeypatch.setattr(forge_module, "_LOOKUP_TIMEOUT_SECONDS", own)

        def answer(path: str, headers: dict) -> list | dict:
            return _SHUT_PR if "/pulls/main/" in path else [_OTHER_PR]

        srv = _start_server(status=200, response=answer)
        try:
            forge = ForgejoForge(api_base=srv.base_url, owner="acme", repo="deploy", token="TKN")
            with pytest.raises(ForgeError, match="timed out"):
                forge.find_pull_request(head=_BRANCH, base="main", seconds=left)
        finally:
            srv.stop()

    def test_an_echoed_basic_credential_is_not_in_the_error(self):
        def answer(path: str, headers: dict) -> dict:
            return {"message": f"refused {headers['authorization']}"}

        srv = _start_server(status=401, response=answer)
        try:
            forge = ForgejoForge(
                api_base=srv.base_url, owner="a", repo="b", token="PW", username="dfe-admin"
            )
            with pytest.raises(ForgeError) as info:
                forge.find_open_pull_request(head=_BRANCH, base="main")
            assert base64.b64encode(b"dfe-admin:PW").decode() not in str(info.value)
        finally:
            srv.stop()

    @pytest.mark.parametrize(
        "link",
        [
            "http://user:pw@forge/pr/7",
            "http://forge/pr/7?private_token=abc",
            "http://forge/pr/7#abc",
            "http://forge/s3cret-value/pr/7",
            "javascript:alert(1)",
            "http://[forge/pr/7",
            None,
        ],
    )
    def test_a_link_that_could_hold_a_credential_is_dropped(self, link):
        opened = _OPEN_PR | {"html_url": link}

        def answer(path: str, headers: dict) -> list | dict:
            return [opened] if "state=open" in path else opened

        srv = _start_server(status=200, response=answer)
        try:
            forge = ForgejoForge(api_base=srv.base_url, owner="a", repo="b", token="s3cret-value")
            found = forge.find_open_pull_request(head=_BRANCH, base="main")
            assert found
            assert found.url == ""
            assert forge.open_pull_request(head="h", base="main", title="t", body="b").url == ""
        finally:
            srv.stop()

    @pytest.mark.parametrize(
        ("forge_cls", "response"),
        [
            (ForgejoForge, [{"number": 1}]),
            (ForgejoForge, {"message": "no"}),
            (ForgejoForge, {"number": None}),
            (GitHubForge, [{"number": 7}]),
            (GitLabForge, [{"iid": 3}]),
        ],
    )
    @pytest.mark.parametrize("opens", [False, True], ids=["lookup", "open"])
    def test_an_answer_of_another_shape_is_a_forge_error(self, forge_cls, response, opens):
        srv = _start_server(status=200, response=response)
        try:
            forge = forge_cls(api_base=srv.base_url, owner="a", repo="b", token="t")
            with pytest.raises(ForgeError, match="shape"):
                if opens:
                    forge.open_pull_request(head=_BRANCH, base="main", title="t", body="b")
                else:
                    forge.find_open_pull_request(head=_BRANCH, base="main")
        finally:
            srv.stop()

    @pytest.mark.parametrize("forge_cls", [ForgejoForge, GitHubForge, GitLabForge])
    def test_a_refused_lookup_raises_without_the_secret(self, forge_cls):
        srv = _start_server(status=401, response={"message": "bad token s3cret-value"})
        try:
            forge = forge_cls(api_base=srv.base_url, owner="a", repo="b", token="s3cret-value")
            with pytest.raises(ForgeError) as info:
                forge.find_open_pull_request(head=_BRANCH, base="main")
            assert info.value.status == 401
            assert "s3cret-value" not in str(info.value)
        finally:
            srv.stop()


class TestSplitRepoUrl:
    @pytest.mark.parametrize(
        ("url", "host", "owner", "repo"),
        [
            ("https://github.com/acme/deploy.git", "github.com", "acme", "deploy"),
            ("https://git.example.com/acme/deploy", "git.example.com", "acme", "deploy"),
            ("git@github.com:acme/deploy.git", "github.com", "acme", "deploy"),
            ("ssh://git@git.example.com/acme/deploy.git", "git.example.com", "acme", "deploy"),
            ("https://gitlab.com/grp/sub/deploy.git", "gitlab.com", "grp/sub", "deploy"),
            ("HTTPS://github.com/acme/deploy.git", "github.com", "acme", "deploy"),
            ("Ssh://git@git.example.com/acme/deploy.git", "git.example.com", "acme", "deploy"),
        ],
    )
    def test_shapes(self, url, host, owner, repo):
        c = _split_repo_url(url)
        assert (c.host, c.owner, c.repo) == (host, owner, repo)

    def test_bad_url_raises(self):
        with pytest.raises(ValueError):
            _split_repo_url("not-a-url")

    def test_http_port_is_kept_in_the_authority(self):
        # A self-hosted forge on a non-default port is the DFE DEFAULT (Forgejo
        # :3000), and the API answers on the same port as the git remote.
        c = _split_repo_url(
            "http://dfe-forgejo.forgejo.svc.cluster.local:3000/dfe-admin/deploy.git"
        )
        assert c.authority == "dfe-forgejo.forgejo.svc.cluster.local:3000"
        # host stays bare so provider inference / the github.com check never see a port.
        assert c.host == "dfe-forgejo.forgejo.svc.cluster.local"

    def test_authority_matches_host_when_no_port(self):
        c = _split_repo_url("https://git.example.com/acme/deploy.git")
        assert c.authority == c.host == "git.example.com"

    def test_ssh_port_is_not_carried_into_the_api_authority(self):
        # ssh://host:2222 is the SSH port -- the REST API is not there, so carrying
        # it would swap one unreachable api_base for another.
        c = _split_repo_url("ssh://git@git.example.com:2222/acme/deploy.git")
        assert c.authority == "git.example.com"


class TestBuildForge:
    def _gs(self, **kw: Any) -> GitopsSettings:
        base: dict[str, Any] = {
            "enabled": True,
            "push": True,
            "repo_url": "https://git.example.com/acme/deploy.git",
        }
        base.update(kw)
        return GitopsSettings(**base)

    def test_infers_forgejo_for_selfhosted(self):
        forge = build_forge(self._gs())
        assert isinstance(forge, ForgejoForge)
        assert forge._base == "https://git.example.com"

    def test_infers_github(self):
        forge = build_forge(self._gs(repo_url="https://github.com/acme/deploy.git"))
        assert isinstance(forge, GitHubForge)
        assert forge._base == "https://api.github.com"

    def test_infers_gitlab(self):
        forge = build_forge(self._gs(repo_url="https://gitlab.com/acme/deploy.git"))
        assert isinstance(forge, GitLabForge)

    def test_provider_override_and_api_base(self):
        forge = build_forge(
            self._gs(forge_provider="github", forge_api_base="https://ghe.corp/api/v3")
        )
        assert isinstance(forge, GitHubForge)
        assert forge._base == "https://ghe.corp/api/v3"

    def test_selfhosted_api_base_keeps_the_remote_port(self):
        # REGRESSION (live 2026-07-17): the api_base was built from urlsplit().hostname,
        # which drops the port, so the in-cluster Forgejo remote became
        # http://dfe-forgejo...  -> :80, nothing listening. The PR POST hung for the
        # full 15s client timeout and surfaced as "forgejo PR request error: timed out",
        # i.e. review PRs could never work on ANY self-hosted forge on a non-default
        # port. Worse, the blocking call sat in an async endpoint, so it starved the
        # event loop until the health probes failed and the engine was killed.
        forge = build_forge(
            self._gs(
                repo_url="http://dfe-forgejo.forgejo.svc.cluster.local:3000/dfe-admin/deploy.git"
            )
        )
        assert isinstance(forge, ForgejoForge)
        assert forge._base == "http://dfe-forgejo.forgejo.svc.cluster.local:3000"

    def test_selfhosted_github_api_base_keeps_the_remote_port(self):
        # GitHub Enterprise derives /api/v3 from the remote, so it needs the port too.
        # provider is explicit: "ghe.corp" carries no "github" for _infer_provider.
        forge = build_forge(
            self._gs(forge_provider="github", repo_url="https://ghe.corp:8443/acme/deploy.git")
        )
        assert isinstance(forge, GitHubForge)
        assert forge._base == "https://ghe.corp:8443/api/v3"

    @pytest.mark.parametrize(
        ("repo_url", "operator", "expected"),
        [
            ("https://github.com/acme/deploy.git", None, "public-rest"),
            ("https://git.example.com/acme/deploy.git", None, None),
            ("https://github.com/acme/deploy.git", "corp-proxy", "corp-proxy"),
            ("https://git.example.com/acme/deploy.git", "corp-proxy", "corp-proxy"),
        ],
        ids=["github-api", "self-hosted", "operator-wins-on-github", "operator-on-self-hosted"],
    )
    def test_the_tls_exception_is_public_rest_for_github_and_the_operators_otherwise(
        self, repo_url, operator, expected
    ):
        exception = (
            TlsException("corp-proxy", "the proxy re-signs with P-256", signatures="public_pki")
            if operator
            else None
        )

        forge = build_forge(self._gs(repo_url=repo_url), OutboundTls(exception=exception))

        assert isinstance(forge, _RestForge)
        assert (forge._tls.exception.name if forge._tls.exception else None) == expected
        assert forge._tls.profile is CryptoProfile.CNSA2

    def test_none_when_push_off(self):
        assert build_forge(self._gs(push=False)) is None

    def test_none_when_no_repo_url(self):
        assert build_forge(self._gs(repo_url="")) is None

    def test_none_when_disabled(self):
        assert build_forge(self._gs(enabled=False)) is None

    def test_none_when_unparseable(self):
        assert build_forge(self._gs(repo_url="garbage")) is None


_GITHUB_422 = '{"message":"Validation Failed","errors":[{"resource":"PullRequest","message":"%s"}]}'


@pytest.mark.parametrize(
    ("status", "text", "exists"),
    [
        (422, _GITHUB_422 % "A pull request already exists for acme:dfe/rule/x.", True),
        (409, '{"message":"pull request already exists for these targets [id: 3]"}', True),
        (
            409,
            '{"message":["Another open merge request already exists for this source: !5"]}',
            True,
        ),
        (422, _GITHUB_422 % "No commits between main and dfe/rule/x", False),
        (409, '{"message":"Branch cannot be merged"}', False),
        (500, "pull request already exists", False),
        (None, "timed out", False),
    ],
)
def test_only_a_pr_that_is_already_open_counts_as_one(status, text, exists):
    assert ForgeError(f"forge PR failed: {text}", status=status).exists is exists
