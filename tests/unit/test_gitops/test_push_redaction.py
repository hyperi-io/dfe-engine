#  Project:      dfe-engine
#  File:         tests/unit/test_gitops/test_push_redaction.py
#  Purpose:      The deploy-repo token never reaches a log or an error message
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A gitops push must not print the deploy-repo token.

``dulwich.porcelain.push`` writes ``Push to <remote_location> successful.`` to its
``errstream`` (stderr by default) and puts the same URL in its failure message, and
``remote_location`` is the URL AS SUPPLIED. HTTPS auth has to be carried in that URL
(porcelain takes no credential kwargs), so every publish used to log
``Push to http://dfe-admin:<token>@forge/deploy.git successful.`` in clear.

Real git throughout: a dulwich WSGI git server on loopback is the remote, the push
is a real HTTPS-shaped push with credentials in the URL, and the assertion reads
file-descriptor-level captured output - so it sees whatever ANY layer writes to
stderr, not just what this code chose to log.

The same token must not survive on disk either: ``porcelain.clone`` persists the URL
it cloned from into ``.git/config`` and the reflogs, so the clone is scrubbed back to
the bare URL and its reflogs are deleted.
"""

import base64
import threading
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
from dulwich import porcelain
from dulwich.repo import Repo
from dulwich.server import DictBackend
from dulwich.web import make_wsgi_chain

from dfe_engine.gitops.dulwich_auth import (
    RedactingErrStream,
    authed_https_url,
    redact_credentials,
)
from dfe_engine.gitops.repo import GitopsRemoteError, GitopsRepo
from dfe_engine.sigma.providers.base import ProviderConfig, ProviderKind
from dfe_engine.sigma.providers.git_repo import GitRepoProvider
from tests.support.loopback import stop_server

_TOKEN = "s3cr3t-deploy-token"
_USER = "dfe-admin"


class _QuietHandler(WSGIRequestHandler):
    """Request handler that does not narrate to stderr (the stream under test)."""

    def log_message(self, format: str, *args) -> None:
        return None


@pytest.fixture
def logged_debug(monkeypatch):
    """Collect the debug lines the redacting stream emits, in order."""
    from dfe_engine.gitops import dulwich_auth

    lines: list[str] = []
    monkeypatch.setattr(dulwich_auth.logger, "debug", lines.append)
    return lines


def _serve_remote(tmp_path: Path, wrap=None):
    """Serve a bare repo seeded with one commit over git-over-HTTP on loopback.

    Yields ``(url, branch)``. The seed goes in over the local path so the fixture
    itself never pushes over HTTP - only the code under test does. ``wrap`` takes the
    WSGI app and returns the one served.
    """
    bare = tmp_path / "remote.git"
    porcelain.init(str(bare), bare=True)

    seed = tmp_path / "seed"
    porcelain.init(str(seed))
    (seed / "README").write_text("seed\n", encoding="utf-8")
    porcelain.add(str(seed), paths=[str(seed / "README")])
    porcelain.commit(str(seed), message=b"init", author=b"t <t@t>", committer=b"t <t@t>")
    branch = porcelain.active_branch(str(seed)).decode()
    porcelain.push(str(seed), str(bare), f"refs/heads/{branch}".encode())

    app = make_wsgi_chain(DictBackend({"/": Repo(str(bare))}))
    server = make_server("127.0.0.1", 0, wrap(app) if wrap else app, handler_class=_QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", branch
    finally:
        stop_server(server, thread)


@pytest.fixture
def git_http_remote(tmp_path: Path):
    """A real git-over-HTTP remote on loopback, seeded with one commit."""
    yield from _serve_remote(tmp_path)


@pytest.fixture
def git_http_remote_with_token_auth(tmp_path: Path):
    """The same remote behind basic auth that takes only the forge token user and ``_TOKEN``.

    Yields ``(url, branch)``. A request with any other Authorization, or none, gets a 401.
    """
    expected = "Basic " + base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode()

    def requiring_token(app):
        def guarded(environ, start_response):
            if environ.get("HTTP_AUTHORIZATION") != expected:
                start_response(
                    "401 Unauthorized",
                    [("WWW-Authenticate", 'Basic realm="deploy"'), ("Content-Length", "0")],
                )
                return [b""]
            return app(environ, start_response)

        return guarded

    yield from _serve_remote(tmp_path, requiring_token)


def test_the_dulwich_success_line_loses_its_credentials():
    line = "Push to http://dfe-admin:s3cr3t@forge.svc:3000/dfe-admin/deploy.git successful."
    redacted = redact_credentials(line)
    assert "s3cr3t" not in redacted
    assert redacted.startswith("Push to http://***@forge.svc:3000/dfe-admin/deploy.git")


@pytest.mark.parametrize(
    "token",
    ["s3c@r3t", "s3c/r3t", "s3c@r/3t"],
    ids=["at-sign", "slash", "at-sign-then-slash"],
)
def test_a_token_holding_a_url_character_loses_every_part(token):
    line = f"Push to http://dfe-admin:{token}@forge.svc:3000/deploy.git successful."
    redacted = redact_credentials(line)
    assert redacted == "Push to http://***@forge.svc:3000/deploy.git successful."


def test_a_credential_free_url_is_left_alone():
    for url in ("https://github.com/hyperi-io/dfe-engine.git", "ssh://git@forge/deploy.git"):
        assert redact_credentials(url) == url


def test_the_errstream_never_puts_the_token_on_stderr(capfd):
    stream = RedactingErrStream()
    written = stream.write(
        b"Push to http://dfe-admin:s3cr3t@forge.svc:3000/dfe-admin/deploy.git successful.\n"
    )
    assert written > 0  # dulwich checks the byte count it wrote
    captured = capfd.readouterr()
    assert "s3cr3t" not in captured.out + captured.err


def test_a_url_split_across_two_writes_is_still_redacted(logged_debug):
    # dulwich writes progress in whatever sizes the transport hands it, so the
    # userinfo can straddle a chunk boundary.
    head, tail = b"Push to http://dfe-admin:s3c", b"r3t@forge.svc/deploy.git successful.\n"
    stream = RedactingErrStream()
    assert stream.write(head) == len(head)
    assert stream.write(tail) == len(tail)
    stream.close()

    assert "s3cr3t" not in "".join(logged_debug)
    assert logged_debug == ["Push to http://***@forge.svc/deploy.git successful."]


def test_carriage_return_progress_is_split_and_redacted_line_by_line(logged_debug):
    """Sideband progress overwrites in place with \\r and only ends with \\n.

    Splitting on \\n alone buffered a whole fetch's progress into one blob that was
    redacted only at EOF, so a credentialed URL inside it sat unredacted meanwhile.
    """
    stream = RedactingErrStream()
    stream.write(
        b"Fetching http://dfe-admin:s3cr3t@forge.svc/deploy.git\r"
        b"Counting objects: 5\rCounting objects: 9, done.\n"
    )

    assert logged_debug == [
        "Fetching http://***@forge.svc/deploy.git",
        "Counting objects: 5",
        "Counting objects: 9, done.",
    ]


def test_a_crlf_line_does_not_log_an_empty_second_line(logged_debug):
    stream = RedactingErrStream()
    stream.write(b"Push to http://forge.svc/deploy.git successful.\r\n")
    stream.close()
    assert logged_debug == ["Push to http://forge.svc/deploy.git successful."]


def test_an_unterminated_line_is_flushed_redacted_on_close(logged_debug):
    stream = RedactingErrStream()
    stream.write(b"Push to http://dfe-admin:s3cr3t@forge.svc/deploy.git")
    assert logged_debug == []  # still buffered: no newline has arrived
    stream.close()
    assert logged_debug == ["Push to http://***@forge.svc/deploy.git"]


def test_a_real_credentialed_push_keeps_the_token_out_of_every_stream(
    tmp_path: Path, git_http_remote, capfd
):
    url, branch = git_http_remote
    work = tmp_path / "work"
    repo = GitopsRepo(
        local_path=str(work),
        repo_url=url,
        branch=branch,
        push=True,
        username=_USER,
        token=_TOKEN,
    )
    repo.ensure()
    result = repo.publish({"deploy/values.yaml": "replicas: 1\n"}, message="publish me")
    assert result.pushed is True

    check = tmp_path / "check"
    porcelain.clone(url, str(check))
    assert (check / "deploy" / "values.yaml").read_text() == "replicas: 1\n"

    captured = capfd.readouterr()
    assert _TOKEN not in captured.out + captured.err


def test_a_token_with_no_username_pushes_as_the_forge_token_user(
    tmp_path: Path, git_http_remote_with_token_auth
):
    """gitops.username defaults to empty, so a token-only config is the common one."""
    url, branch = git_http_remote_with_token_auth
    work = tmp_path / "work"
    repo = GitopsRepo(
        local_path=str(work), repo_url=url, branch=branch, push=True, username="", token=_TOKEN
    )
    repo.ensure()
    result = repo.publish({"deploy/values.yaml": "replicas: 1\n"}, message="publish me")

    assert result.pushed is True
    assert _TOKEN not in (work / ".git" / "config").read_text(encoding="utf-8")


def _files_holding(root: Path, secret: str) -> list[str]:
    """Every file under *root* with *secret* in its bytes."""
    return [
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file() and secret.encode() in path.read_bytes()
    ]


@pytest.mark.parametrize("in_url", [False, True], ids=["token-setting", "token-in-url"])
def test_the_clone_does_not_keep_the_token_on_disk(tmp_path: Path, git_http_remote, in_url):
    """porcelain.clone persists the URL it cloned from. The scrub takes the creds back out.

    dulwich writes the URL into ``.git/config`` and into the reflog. Both sit on the
    config volume, readable by any co-located sidecar, exec shell or volume snapshot.
    """
    url, branch = git_http_remote
    work = tmp_path / "work"
    with_creds = f"http://{_USER}:{_TOKEN}@{url.removeprefix('http://')}"
    repo = GitopsRepo(
        local_path=str(work),
        repo_url=with_creds if in_url else url,
        branch=branch,
        push=True,
        username="" if in_url else _USER,
        token="" if in_url else _TOKEN,
    )
    repo.ensure()

    config = (work / ".git" / "config").read_text(encoding="utf-8")
    assert _files_holding(work, _TOKEN) == []
    assert f"{_USER}:" not in config
    assert url in config  # the bare URL is still the remote, so fetch/push resolve

    # A push re-supplies the credential per op, and must not write it back either.
    assert repo.publish({"deploy/values.yaml": "replicas: 1\n"}, message="publish me").pushed
    assert _files_holding(work, _TOKEN) == []


def test_reusing_an_existing_clone_rescrubs_the_stored_credentials(tmp_path: Path, git_http_remote):
    """A clone made before the scrub, or one that died first, would otherwise keep the token."""
    url, branch = git_http_remote
    work = tmp_path / "work"
    porcelain.clone(f"http://{_USER}:{_TOKEN}@{url.removeprefix('http://')}", str(work))
    held = _files_holding(work / ".git", _TOKEN)
    assert "config" in held
    assert any(name.startswith("logs/") for name in held)

    GitopsRepo(
        local_path=str(work),
        repo_url=url,
        branch=branch,
        username=_USER,
        token=_TOKEN,
    ).ensure()
    assert _files_holding(work, _TOKEN) == []


@pytest.mark.parametrize("repo_url", ["", "git@forge.example:acme/deploy.git"], ids=["none", "ssh"])
def test_a_clone_moved_off_https_keeps_no_old_reflog(tmp_path: Path, git_http_remote, repo_url):
    """The reflogs go whatever the remote is now, because an older one may have had a token."""
    url, _branch = git_http_remote
    work = tmp_path / "work"
    porcelain.clone(f"http://{_USER}:{_TOKEN}@{url.removeprefix('http://')}", str(work))

    GitopsRepo(local_path=str(work), repo_url=repo_url).ensure()

    assert not (work / ".git" / "logs").exists()


def test_credentials_reach_the_remote_whatever_they_hold():
    """An email address as the username, and a secret stored with a trailing newline."""
    url = authed_https_url("https://forge.example/r.git", "bot@example.com", "a/b:c\n")
    assert url == "https://bot%40example.com:a%2Fb%3Ac@forge.example/r.git"
    assert "a%2Fb" not in redact_credentials(url)


def test_the_sigma_cache_clone_keeps_no_token_from_its_url(tmp_path: Path, git_http_remote):
    """A token written into the provider's URL is taken out with no secret configured."""
    url, branch = git_http_remote
    provider = GitRepoProvider(
        ProviderConfig(
            name="rules",
            kind=ProviderKind.GIT_REPO,
            options={
                "url": f"http://{_USER}:{_TOKEN}@{url.removeprefix('http://')}",
                "branch": branch,
            },
        ),
        work_dir=tmp_path / "cache",
    )
    provider._clone_or_refresh()
    provider._clone_or_refresh()

    assert _files_holding(tmp_path / "cache", _TOKEN) == []


def test_an_empty_token_still_scrubs_the_userinfo_off_disk(tmp_path: Path, git_http_remote):
    """A clone holding userinfo from earlier credentials is scrubbed with no token set."""
    url, branch = git_http_remote
    work = tmp_path / "work"
    porcelain.clone(f"http://{_USER}:@{url.removeprefix('http://')}", str(work))
    assert _USER in (work / ".git" / "config").read_text(encoding="utf-8")

    GitopsRepo(
        local_path=str(work),
        repo_url=url,
        branch=branch,
        username=_USER,
        token="",
    ).ensure()
    config = (work / ".git" / "config").read_text(encoding="utf-8")
    assert _USER not in config
    assert url in config  # the bare URL is still the remote, so fetch/push resolve


def test_a_failed_credentialed_push_keeps_the_token_out_of_the_error(tmp_path: Path, capfd):
    work = tmp_path / "work"
    porcelain.init(str(work))
    (work / "a.yaml").write_text("a: 1\n", encoding="utf-8")
    porcelain.add(str(work), paths=[str(work / "a.yaml")])
    porcelain.commit(str(work), message=b"init", author=b"t <t@t>", committer=b"t <t@t>")

    # Port 1 is never listening, so the push fails inside dulwich with the URL to hand.
    repo = GitopsRepo(
        local_path=str(work),
        repo_url="http://127.0.0.1:1/dfe-admin/deploy.git",
        branch=porcelain.active_branch(str(work)).decode(),
        push=True,
        username=_USER,
        token=_TOKEN,
    )
    with pytest.raises(GitopsRemoteError) as caught:
        repo.publish({"b.yaml": "b: 2\n"}, message="will not land")

    assert _TOKEN not in str(caught.value)
    captured = capfd.readouterr()
    assert _TOKEN not in captured.out + captured.err
