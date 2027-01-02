"""Real-git tests for GitopsRepo (dulwich, tempdirs -- no mocks)."""

import io
import random
import shutil
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from dulwich import porcelain
from dulwich.objects import Commit, ObjectID, Tree
from dulwich.refs import Ref
from dulwich.repo import Repo

from dfe_engine.gitops import repo as repo_module
from dfe_engine.gitops.repo import (
    GitopsRefusedError,
    GitopsRemoteError,
    GitopsRepo,
    GitopsUnavailableError,
    PublishResult,
    read_scope,
)
from dfe_engine.settings import GitopsReadSettings, GitopsWriteSettings
from tests.support.present import present

# The hanging-forge tests must fail on the timeout, not on the machine being slow.
_HANG_TIMEOUT_SECONDS = 1.0
_HANG_BOUND_SECONDS = 10.0
_HANG_READ = GitopsReadSettings(timeout_seconds=_HANG_TIMEOUT_SECONDS)


def _bare_remote(tmp_path: Path) -> str:
    remote = tmp_path / "remote.git"
    porcelain.init(str(remote), bare=True)
    return str(remote)


@pytest.mark.parametrize(
    ("branch", "relative"), [("main", False), ("deploy", False), ("main", True)]
)
def test_publish_writes_commits_and_reports_change(
    tmp_path: Path, monkeypatch, branch: str, relative: bool
) -> None:
    work = tmp_path / "work"
    monkeypatch.chdir(tmp_path)
    repo = GitopsRepo(
        local_path="work" if relative else str(work), repo_url="", branch=branch, push=False
    )
    repo.ensure()
    assert porcelain.active_branch(str(work)) == branch.encode()
    assert repo.merge_target() == branch
    result = repo.publish(
        {
            "argocd/appproject-local.yaml": "kind: AppProject\n",
            "ddl/x.sql": "CREATE TABLE x;\n",
        },
        message="seed",
    )
    assert isinstance(result, PublishResult)
    assert result.changed is True
    assert result.commit_sha
    assert "argocd/appproject-local.yaml" in result.files
    assert (work / "ddl" / "x.sql").read_text() == "CREATE TABLE x;\n"


def test_publish_is_noop_when_unchanged(tmp_path: Path) -> None:
    work = tmp_path / "work"
    repo = GitopsRepo(local_path=str(work), repo_url="", branch="main", push=False)
    repo.ensure()
    arts = {"a.yaml": "x: 1\n"}
    first = repo.publish(arts, message="one")
    assert first.changed is True
    second = repo.publish(arts, message="two")
    assert second.changed is False
    assert second.commit_sha is None


def test_a_removal_of_a_file_already_gone_from_disk_is_committed(tmp_path: Path) -> None:
    repo = GitopsRepo(local_path=str(tmp_path / "work"))
    repo.ensure()
    repo.publish({"a.yaml": "x: 1\n", "b.yaml": "x: 1\n"}, message="one")
    (repo.path / "a.yaml").unlink()

    removed = repo.publish({}, message="two", deletions=["a.yaml", "never-there.yaml"])

    assert (removed.changed, removed.files) == (True, ["a.yaml"])
    assert porcelain.ls_files(str(repo.path)) == [b"b.yaml"]


def test_publish_clones_and_pushes_to_remote(tmp_path: Path) -> None:
    remote = _bare_remote(tmp_path)
    work = tmp_path / "work"
    # Seed the bare remote with an initial commit so it has a default branch.
    seed = tmp_path / "seed"
    porcelain.clone(remote, str(seed))
    (seed / "README").write_text("seed\n", encoding="utf-8")
    porcelain.add(str(seed), paths=[str(seed / "README")])
    porcelain.commit(str(seed), message=b"init", author=b"t <t@t>", committer=b"t <t@t>")
    branch = porcelain.active_branch(str(seed)).decode()
    porcelain.push(str(seed), remote, f"refs/heads/{branch}".encode())

    repo = GitopsRepo(local_path=str(work), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    res = repo.publish({"f.yaml": "v: 1\n"}, message="push me")
    assert res.changed is True
    assert res.pushed is True

    check = tmp_path / "check"
    porcelain.clone(remote, str(check))
    assert (check / "f.yaml").read_text() == "v: 1\n"


def _seeded_remote(tmp_path: Path) -> tuple[str, str]:
    """A bare remote with one commit, and the branch it lives on."""
    remote = _bare_remote(tmp_path)
    seed = tmp_path / "seed"
    porcelain.clone(remote, str(seed))
    (seed / "README").write_text("seed\n", encoding="utf-8")
    porcelain.add(str(seed), paths=[str(seed / "README")])
    porcelain.commit(str(seed), message=b"init", author=b"t <t@t>", committer=b"t <t@t>")
    branch = porcelain.active_branch(str(seed)).decode()
    porcelain.push(str(seed), remote, f"refs/heads/{branch}".encode())
    return remote, branch


def _remote_files(tmp_path: Path, remote: str, name: str) -> set[str]:
    check = tmp_path / name
    porcelain.clone(remote, str(check))
    return {p.name for p in check.iterdir() if p.is_file() and p.name != "README"}


def test_a_second_clone_publishes_on_the_remote_head(tmp_path: Path) -> None:
    """Two replicas, two clones: the write lands on top of what the other pushed."""
    remote, branch = _seeded_remote(tmp_path)
    first = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    second = GitopsRepo(local_path=str(tmp_path / "b"), repo_url=remote, branch=branch, push=True)
    first.ensure()
    second.ensure()

    assert first.publish({"a.yaml": "a: 1\n"}, message="from a").pushed is True
    res = second.publish({"b.yaml": "b: 1\n"}, message="from b")
    assert res.pushed is True

    assert _remote_files(tmp_path, remote, "check") == {"a.yaml", "b.yaml"}
    assert (tmp_path / "b" / "a.yaml").read_text() == "a: 1\n"


def test_a_push_the_remote_moved_under_is_re_applied_once(tmp_path: Path, monkeypatch) -> None:
    """The remote moves between the fetch and the push: the write is redone on its head."""
    remote, branch = _seeded_remote(tmp_path)
    first = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    second = GitopsRepo(local_path=str(tmp_path / "b"), repo_url=remote, branch=branch, push=True)
    first.ensure()
    second.ensure()

    real_push = second._push_refspec
    pushes: list[bytes] = []

    def racing_push(refspec: bytes) -> None:
        # The fetch saw a quiet remote. The other replica then pushes before this
        # clone's first push goes out.
        pushes.append(refspec)
        if len(pushes) == 1:
            first.publish({"a.yaml": "a: 1\n"}, message="from a")
        real_push(refspec)

    monkeypatch.setattr(second, "_push_refspec", racing_push)
    res = second.publish({"b.yaml": "b: 1\n"}, message="from b")
    assert res.pushed is True
    assert len(pushes) == 2

    assert _remote_files(tmp_path, remote, "check") == {"a.yaml", "b.yaml"}


def test_a_rejected_push_with_a_quiet_remote_stays_an_error(tmp_path: Path, monkeypatch) -> None:
    """Only a moved remote earns the retry. Any other rejection is raised as it was."""
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    head = repo.head_revision()
    pushes: list[bytes] = []

    def refuse(refspec: bytes) -> None:
        pushes.append(refspec)
        raise GitopsRemoteError("remote said no")

    monkeypatch.setattr(repo, "_push_refspec", refuse)
    with pytest.raises(GitopsRemoteError, match="remote said no"):
        repo.publish({"a.yaml": "a: 1\n"}, message="from a")

    assert len(pushes) == 2
    assert repo.head_revision() == head
    assert not (tmp_path / "a" / "a.yaml").exists()


@pytest.mark.parametrize("branch_write", [False, True], ids=["main", "review"])
@pytest.mark.parametrize(
    ("lands", "asked"),
    [(True, True), (False, True), (False, False)],
    ids=["landed", "never-landed", "remote-silent"],
)
def test_an_unanswered_push_is_settled_by_asking_the_remote(
    tmp_path: Path, monkeypatch, lands: bool, asked: bool, branch_write: bool
) -> None:
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    head = repo.head_revision()
    push, fetch = repo._push_refspec, repo._fetch_refs

    def unanswered(refspec: bytes) -> None:
        if lands:
            push(refspec)
        if not asked:
            monkeypatch.setattr(repo, "_fetch_refs", _silent)
        raise GitopsUnavailableError("gitops deploy repo unreachable")

    def _silent(*, write: bool) -> dict[bytes, bytes]:
        raise GitopsUnavailableError("gitops deploy repo unreachable")

    monkeypatch.setattr(repo, "_push_refspec", unanswered)

    def _publish() -> PublishResult:
        target = "review/a" if branch_write else None
        return repo.publish({"a.yaml": "a: 1\n"}, message="from a", branch=target)

    if lands:
        assert _publish().pushed is True
    else:
        with pytest.raises(GitopsUnavailableError) as raised:
            _publish()
        assert raised.value.unconfirmed is True
    monkeypatch.setattr(repo, "_fetch_refs", fetch)

    # Main holds the commit only when it landed there, and a branch only when it was pushed.
    on_main = lands and not branch_write
    assert (repo.head_revision() != head) is on_main
    assert (tmp_path / "a" / "a.yaml").exists() is on_main
    local_branches = porcelain.branch_list(str(tmp_path / "a"))
    assert (b"review/a" in local_branches) is (branch_write and lands)


@pytest.mark.parametrize("create_only", [False, True], ids=["change", "create"])
@pytest.mark.parametrize(
    ("kind", "asked", "unconfirmed"),
    [
        (GitopsRefusedError, True, False),
        (GitopsRefusedError, False, False),
        (GitopsRemoteError, True, False),
        (GitopsRemoteError, False, True),
    ],
    ids=["refused", "refused-then-silent", "failed", "failed-then-silent"],
)
def test_a_failed_review_push_says_whether_it_is_confirmed_and_leaves_no_local_branch(
    tmp_path: Path,
    monkeypatch,
    create_only: bool,
    kind: type[GitopsRemoteError],
    asked: bool,
    unconfirmed: bool,
) -> None:
    """A local branch the remote never took would read as an open review."""
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    fetch = repo._fetch_refs

    def silent_to_writes(*, write: bool) -> dict[bytes, bytes]:
        if write or not asked:
            raise GitopsUnavailableError("gitops deploy repo unreachable")
        return fetch(write=write)

    def refuse(refspec: bytes) -> None:
        monkeypatch.setattr(repo, "_fetch_refs", silent_to_writes)
        raise kind("the push failed")

    monkeypatch.setattr(repo, "_push_refspec", refuse)
    with pytest.raises(GitopsRemoteError, match="the push failed") as raised:
        repo.publish(
            {"a.yaml": "a: 1\n"}, message="from a", branch="review/a", create_only=create_only
        )

    assert raised.value.unconfirmed is unconfirmed
    assert b"review/a" not in porcelain.branch_list(str(tmp_path / "a"))


def test_a_first_commit_the_remote_never_took_leaves_no_trace(tmp_path: Path, monkeypatch) -> None:
    """An empty deploy repo has no commit for the clone to move back to."""
    remote = _bare_remote(tmp_path)
    work = tmp_path / "a"
    # An empty remote can't be cloned, so the clone is one made before it had a remote.
    porcelain.init(str(work))
    branch = porcelain.active_branch(str(work)).decode()
    repo = GitopsRepo(local_path=str(work), repo_url=remote, branch=branch, push=True)
    repo.ensure()

    def refuse(refspec: bytes) -> None:
        raise GitopsRemoteError("remote said no")

    with monkeypatch.context() as patched:
        patched.setattr(repo, "_push_refspec", refuse)
        with pytest.raises(GitopsRemoteError, match="remote said no"):
            repo.publish({"values/a.yaml": "a: 1\n"}, message="from a")

    assert repo.head_revision() is None
    assert not (tmp_path / "a" / "values" / "a.yaml").exists()
    again = repo.publish({"values/a.yaml": "a: 1\n"}, message="from a")
    assert (again.changed, again.pushed) == (True, True)


@pytest.mark.parametrize("lands", [True, False], ids=["deleted", "not-deleted"])
def test_a_branch_delete_with_its_answer_lost_is_settled_by_asking(
    tmp_path: Path, monkeypatch, lands: bool
) -> None:
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    repo.publish({"a.yaml": "a: 1\n"}, message="from a", branch="review/a")
    push = repo._push_refspec

    def unanswered(refspec: bytes) -> None:
        if lands:
            push(refspec)
        raise GitopsUnavailableError("gitops deploy repo unreachable")

    monkeypatch.setattr(repo, "_push_refspec", unanswered)
    if lands:
        repo.delete_review_branch("review/a")
    else:
        with pytest.raises(GitopsUnavailableError):
            repo.delete_review_branch("review/a")

    assert (b"review/a" in porcelain.branch_list(str(tmp_path / "a"))) is not lands
    assert (b"refs/heads/review/a" in porcelain.ls_remote(remote).refs) is not lands


def _local_commit(work: Path, rel: str, content: str, message: bytes) -> None:
    """Commit a file in ``work`` without pushing it -- a replica mid-write."""
    target = work / rel
    target.write_text(content, encoding="utf-8")
    porcelain.add(str(work), paths=[str(target)])
    porcelain.commit(str(work), message=message, author=b"t <t@t>", committer=b"t <t@t>")


def test_two_clones_writing_on_the_same_base_both_land(tmp_path: Path) -> None:
    """Two replicas, one deploy repo: neither write is lost and neither clone strands."""
    remote, branch = _seeded_remote(tmp_path)
    first = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    second = GitopsRepo(local_path=str(tmp_path / "b"), repo_url=remote, branch=branch, push=True)
    first.ensure()
    second.ensure()

    assert first.publish({"a.yaml": "a: 1\n"}, message="from a").pushed is True
    assert second.publish({"b.yaml": "b: 1\n"}, message="from b").pushed is True
    assert _remote_files(tmp_path, remote, "check") == {"a.yaml", "b.yaml"}

    assert first.publish({"c.yaml": "c: 1\n"}, message="from a again").pushed is True
    assert second.publish({"d.yaml": "d: 1\n"}, message="from b again").pushed is True
    assert _remote_files(tmp_path, remote, "check2") == {"a.yaml", "b.yaml", "c.yaml", "d.yaml"}


def test_a_stranded_clone_still_serves_its_next_write(tmp_path: Path) -> None:
    """A clone left holding a commit the remote never took keeps writing, on its head."""
    remote, branch = _seeded_remote(tmp_path)
    first = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    second = GitopsRepo(local_path=str(tmp_path / "b"), repo_url=remote, branch=branch, push=True)
    first.ensure()
    second.ensure()

    # The state a lost push race leaves behind: a commit on the old base here, and a
    # remote that has moved past it from the other replica.
    _local_commit(tmp_path / "b", "stranded.yaml", "s: 1\n", b"stranded")
    first.publish({"a.yaml": "a: 1\n"}, message="from a")

    res = second.publish({"b.yaml": "b: 1\n"}, message="from b")

    assert res.pushed is True
    assert _remote_files(tmp_path, remote, "check") == {"a.yaml", "b.yaml"}


def test_refresh_takes_a_commit_the_other_clone_pushed(tmp_path: Path) -> None:
    """A clone only sees another replica's write once it takes the remote's head."""
    remote, branch = _seeded_remote(tmp_path)
    first = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    second = GitopsRepo(local_path=str(tmp_path / "b"), repo_url=remote, branch=branch, push=True)
    first.ensure()
    second.ensure()

    first.publish({"a.yaml": "a: 1\n"}, message="from a")
    assert not (tmp_path / "b" / "a.yaml").exists()

    assert second.refresh() is True
    assert (tmp_path / "b" / "a.yaml").read_text() == "a: 1\n"
    assert second.head_revision() == first.head_revision()


def test_refresh_is_a_noop_when_the_remote_has_not_moved(tmp_path: Path) -> None:
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    head = repo.head_revision()

    assert repo.refresh() is False
    assert repo.head_revision() == head


def test_refresh_leaves_a_clone_that_does_not_push_alone(tmp_path: Path) -> None:
    """A clone holding a commit it never pushed is the only copy: never reset it."""
    remote, branch = _seeded_remote(tmp_path)
    pusher = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    keeper = GitopsRepo(local_path=str(tmp_path / "b"), repo_url=remote, branch=branch, push=False)
    pusher.ensure()
    keeper.ensure()

    _local_commit(tmp_path / "b", "local.yaml", "l: 1\n", b"local only")
    pusher.publish({"a.yaml": "a: 1\n"}, message="from a")

    assert keeper.refresh() is False
    assert (tmp_path / "b" / "local.yaml").read_text() == "l: 1\n"


def test_refresh_serves_this_clone_when_the_deploy_repo_is_unreachable(tmp_path: Path) -> None:
    """A forge blip must not fail a read: the clone keeps answering from what it has."""
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    head = repo.head_revision()
    shutil.rmtree(remote)

    assert repo.refresh() is False
    assert repo.head_revision() == head
    assert (tmp_path / "a" / "README").read_text() == "seed\n"


def test_following_the_remote_says_whether_it_answered_this_call(tmp_path: Path) -> None:
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    other = GitopsRepo(local_path=str(tmp_path / "b"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    other.ensure()
    assert repo.follow_remote() is True

    with read_scope():
        repo.refresh()
        other.publish({"b.yaml": "b: 1\n"}, message="from b")
        # A read reuses the head of its scope, and this doesn't.
        assert (repo.refresh(), repo.follow_remote()) == (False, True)
        assert repo.head_revision() == other.head_revision()

        shutil.move(remote, f"{remote}-away")
        assert repo.follow_remote() is False
        # Another thread's read, answered just before the remote went.
        repo._note_reachable()
        assert repo.follow_remote() is False


class _RecordingLogger:
    """Stand-in for the module logger: what a run of failed refreshes actually says."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []

    def warning(self, message: str, **_fields: object) -> None:
        self.warnings.append(message)

    def info(self, message: str, **_fields: object) -> None:
        self.infos.append(message)


@pytest.fixture
def black_holed_forge(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A URL whose listener completes the handshake and then never answers.

    The shape a hung forge has, and the one an unbounded read blocks on: the SYN
    is answered from the kernel's backlog, so the connect succeeds and the client
    waits on a reply that never comes rather than being refused.
    """
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/deploy.git"
    finally:
        listener.close()


def test_remote_head_gives_up_on_a_forge_that_never_answers(
    tmp_path: Path, black_holed_forge: str
) -> None:
    """Unbounded, this blocks for the OS connect timeout with the request open."""
    repo = GitopsRepo(
        local_path=str(tmp_path / "a"),
        repo_url=black_holed_forge,
        branch="main",
        push=True,
        read=_HANG_READ,
    )

    started = time.monotonic()
    with pytest.raises(GitopsRemoteError):
        repo.remote_head()

    assert time.monotonic() - started < _HANG_BOUND_SECONDS


def _clone_then_point_at(tmp_path: Path, url: str) -> GitopsRepo:
    """A populated clone of a real remote, configured against ``url`` from now on."""
    remote, branch = _seeded_remote(tmp_path)
    work = tmp_path / "a"
    porcelain.clone(remote, str(work), branch=branch.encode())
    return GitopsRepo(local_path=str(work), repo_url=url, branch=branch, push=True, read=_HANG_READ)


def test_refresh_serves_this_clone_when_the_forge_stops_answering(
    tmp_path: Path, black_holed_forge: str
) -> None:
    """A forge that hangs is a forge blip: the read answers from what the clone has."""
    repo = _clone_then_point_at(tmp_path, black_holed_forge)
    head = repo.head_revision()

    started = time.monotonic()
    assert repo.refresh() is False

    assert time.monotonic() - started < _HANG_BOUND_SECONDS
    assert repo.head_revision() == head
    assert (tmp_path / "a" / "README").read_text() == "seed\n"


def test_read_remote_file_gives_up_on_a_forge_that_never_answers(
    tmp_path: Path, black_holed_forge: str
) -> None:
    """The review-PR merge poll reads through this. Unbounded, it waits out the OS."""
    repo = _clone_then_point_at(tmp_path, black_holed_forge)

    started = time.monotonic()
    with pytest.raises(GitopsRemoteError):
        repo.read_remote_file("README")

    assert time.monotonic() - started < _HANG_BOUND_SECONDS


def test_read_remote_file_reads_a_file_and_finds_no_file_at_a_directory(tmp_path: Path) -> None:
    """A directory path is absent as a file, so the read answers None rather than raising."""
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    assert repo.publish({"config/hunts/h.yaml": "h: 1\n"}, message="hunt").pushed is True

    assert repo.read_remote_file("config/hunts/h.yaml") == "h: 1\n"
    assert repo.read_remote_file("config/hunts") is None
    assert repo.read_remote_file("config/missing.yaml") is None


def test_ensure_gives_up_cloning_from_a_forge_that_never_answers(
    tmp_path: Path, black_holed_forge: str
) -> None:
    """A clone runs before the engine serves anything, so a hang here holds startup."""
    repo = GitopsRepo(
        local_path=str(tmp_path / "a"),
        repo_url=black_holed_forge,
        branch="main",
        push=True,
        write=GitopsWriteSettings(timeout_seconds=_HANG_TIMEOUT_SECONDS),
    )

    started = time.monotonic()
    with pytest.raises(GitopsRemoteError):
        repo.ensure()

    assert time.monotonic() - started < _HANG_BOUND_SECONDS


def test_a_hanging_forge_is_reported_once_per_outage_not_once_per_read(
    tmp_path: Path, black_holed_forge: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same contract as an unreachable forge: one warning, then quiet until it returns."""
    repo = _clone_then_point_at(tmp_path, black_holed_forge)
    recorder = _RecordingLogger()
    monkeypatch.setattr(repo_module, "logger", recorder)

    for _ in range(3):
        assert repo.refresh() is False

    assert len(recorder.warnings) == 1


def test_a_fetch_that_hangs_leaves_the_read_serving_this_clone(
    tmp_path: Path, black_holed_forge: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The remote answers the advertisement and then stops: still not a failed read."""
    repo = _clone_then_point_at(tmp_path, black_holed_forge)
    head = repo.head_revision()
    monkeypatch.setattr(repo, "remote_head", lambda: "0" * 40)
    recorder = _RecordingLogger()
    monkeypatch.setattr(repo_module, "logger", recorder)

    started = time.monotonic()
    for _ in range(3):
        assert repo.refresh() is False

    assert time.monotonic() - started < _HANG_BOUND_SECONDS
    assert repo.head_revision() == head
    assert len(recorder.warnings) == 1


def test_read_locked_holds_the_tree_lock_across_the_read(tmp_path: Path) -> None:
    """A publish resets and stages under this lock, so a reader must not walk past it."""
    repo = GitopsRepo(local_path=str(tmp_path / "work"), repo_url="", branch="main", push=False)
    repo.ensure()
    contended: list[bool] = []

    def probe() -> None:
        # RLock is reentrant for its owner, so the probe runs on another thread.
        taken = repo._lock.acquire(blocking=False)
        contended.append(not taken)
        if taken:
            repo._lock.release()

    with repo.read_locked():
        prober = threading.Thread(target=probe)
        prober.start()
        prober.join(timeout=_HANG_BOUND_SECONDS)

    assert contended == [True]


def test_a_refused_ref_raises_instead_of_reporting_a_successful_push(tmp_path: Path) -> None:
    """dulwich reports a refused ref in ref_status and returns normally. We must not."""
    remote, branch = _seeded_remote(tmp_path)
    repo = GitopsRepo(local_path=str(tmp_path / "a"), repo_url=remote, branch=branch, push=True)
    repo.ensure()
    _local_commit(tmp_path / "a", "a.yaml", "a: 1\n", b"from a")

    # HEAD resolves to the branch, so the second update is stale by the time it is
    # applied -- the refusal a ref another replica moved produces, on demand.
    branch_ref = f"refs/heads/{branch}".encode()
    result = porcelain.push(
        str(tmp_path / "a"),
        remote,
        [branch_ref, branch_ref + b":HEAD"],
        errstream=io.BytesIO(),
    )
    assert present(result.ref_status)[Ref(b"HEAD")] is not None

    with pytest.raises(GitopsRefusedError, match="refused"):
        repo._raise_on_refused(result)


def _commit(git: Repo, message: str, when: int, *parents: ObjectID) -> ObjectID:
    made = Commit()
    made.tree, made.parents, made.message = Tree().id, list(parents), message.encode()
    made.author = made.committer = b"t <t@t>"
    made.author_time = made.commit_time = when
    made.author_timezone = made.commit_timezone = 0
    git.object_store.add_object(made)
    return made.id


@pytest.mark.parametrize("seconds", [0, 1, 100], ids=["one second", "two seconds", "skewed clocks"])
def test_a_commit_is_in_a_history_whatever_the_clocks_said(tmp_path: Path, seconds: int) -> None:
    """Merged, unmerged and unrelated commits, each stamped by a clock of its own."""
    work = tmp_path / "work"
    repo = GitopsRepo(local_path=str(work), repo_url="", branch="main", push=False)
    repo.ensure()
    dice = random.Random(1474)
    wrong = []
    with Repo(str(work)) as git:
        for graph in range(60):
            histories: dict[ObjectID, set[ObjectID]] = {}
            for number in range(9):
                parents = dice.sample(
                    list(histories), min(len(histories), dice.choice([0, 1, 1, 2]))
                )
                made = _commit(git, f"{graph}.{number}", 1000 + dice.randint(0, seconds), *parents)
                histories[made] = {made}.union(*(histories[parent] for parent in parents))
            head = made
            wrong += [
                (graph, commit in histories[head])
                for commit in histories
                if repo._descends(head, commit) != (commit in histories[head])
            ]
        assert not repo._descends(head, b"1" * 40)

    assert wrong == []


@pytest.fixture
def two_clones(tmp_path: Path) -> tuple[GitopsRepo, GitopsRepo]:
    remote, branch = _seeded_remote(tmp_path)
    mine, theirs = (
        GitopsRepo(local_path=str(tmp_path / name), repo_url=remote, branch=branch, push=True)
        for name in ("mine", "theirs")
    )
    mine.ensure()
    theirs.ensure()
    return mine, theirs


@pytest.mark.parametrize("ahead", [-90, 0, 2, 90])
def test_local_commits_are_pushed_onto_a_head_another_clock_stamped(
    two_clones: tuple[GitopsRepo, GitopsRepo], monkeypatch: pytest.MonkeyPatch, ahead: int
) -> None:
    mine, theirs = two_clones
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + ahead)
    theirs.publish({"theirs.yaml": "x: 1\n"}, message="theirs")
    monkeypatch.setattr(time, "time", now)
    mine.refresh()
    offline = GitopsRepo(local_path=str(mine._path), branch=mine._branch, push=False)
    offline.publish({"mine.yaml": "x: 1\n"}, message="break glass")

    assert mine.push_local_commits().pushed

    theirs.refresh()
    assert (theirs._path / "mine.yaml").exists()


def test_commits_on_another_branch_are_never_reported_pushed(
    two_clones: tuple[GitopsRepo, GitopsRepo],
) -> None:
    mine, theirs = two_clones
    porcelain.checkout(str(mine._path), mine._branch, new_branch="repair")
    offline = GitopsRepo(local_path=str(mine._path), branch=mine._branch, push=False)
    offline.publish({"mine.yaml": "x: 1\n"}, message="break glass")

    with pytest.raises(GitopsRemoteError, match="checked out"):
        mine.push_local_commits()

    theirs.refresh()
    assert not (theirs._path / "mine.yaml").exists()


def test_a_clone_only_behind_moves_to_the_remote_head_with_nothing_to_push(
    two_clones: tuple[GitopsRepo, GitopsRepo],
) -> None:
    mine, theirs = two_clones
    theirs.publish({"theirs.yaml": "x: 1\n"}, message="theirs")

    assert not mine.push_local_commits().changed

    assert mine.head_revision() == theirs.head_revision()
    assert (mine._path / "theirs.yaml").exists()


@pytest.mark.parametrize("ahead", [-90, 0, 90])
def test_a_push_that_landed_is_not_applied_over_the_writes_that_followed(
    two_clones: tuple[GitopsRepo, GitopsRepo], monkeypatch: pytest.MonkeyPatch, ahead: int
) -> None:
    """The answer to the push is lost, and a replica with another clock writes twice on top."""
    mine, theirs = two_clones
    now, real_push = time.time, mine._push_refspec
    landed: list[bytes] = []

    def lost(refspec: bytes) -> None:
        real_push(refspec)
        if landed:
            return
        landed.append(refspec)
        monkeypatch.setattr(time, "time", lambda: now() + ahead)
        for value in (2, 3):
            theirs.publish({"a.yaml": f"x: {value}\n"}, message=f"theirs {value}")
        monkeypatch.setattr(time, "time", now)
        raise GitopsRemoteError("connection reset")

    monkeypatch.setattr(mine, "_push_refspec", lost)

    mine.publish({"a.yaml": "x: 1\n"}, message="mine")

    theirs.refresh()
    assert (theirs._path / "a.yaml").read_text(encoding="utf-8") == "x: 3\n"
