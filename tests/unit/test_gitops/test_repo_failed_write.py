#  Project:      dfe-engine
#  File:         tests/unit/test_gitops/test_repo_failed_write.py
#  Purpose:      A deploy-repo write that fails leaves nothing staged for the next one
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A write that raises part way does not hand its change to the next write.

Every write stages into the clone's one index, so whatever a failed write left there
would go into the next commit under that write's message and author, and out with its
push. A file it wrote but never staged would stay in the tree, where a reader of the
working tree loads it as committed config. Real git, tempdirs, no mocks: a pre-commit
hook refuses the commit, and an object directory that points nowhere refuses a blob.
"""

import stat
from contextlib import nullcontext
from pathlib import Path
from typing import Any, NoReturn

import pytest
from dulwich import porcelain
from dulwich.errors import CommitError
from dulwich.object_store import iter_tree_contents
from dulwich.objects import Blob, Commit
from dulwich.refs import Ref
from dulwich.repo import Repo

from dfe_engine.gitops.repo import (
    GitopsPutBackError,
    GitopsRefusedError,
    GitopsRepo,
    GitopsUnavailableError,
)
from tests.support.deploy_remote import seeded_remote
from tests.support.held_clone import no_reset


def _refuse_commits(repo: GitopsRepo) -> Path:
    """Install a pre-commit hook that fails every commit. Returns it for removal."""
    hook = repo.path / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    return hook


def _refuse_a_blob(repo: GitopsRepo, tmp_path: Path) -> tuple[bytes, Path]:
    """File content the object store will refuse, and the directory pointed nowhere.

    Commit ids vary with the clock, so the content is chosen to land in an object
    directory the clone does not use yet. Pointing that one nowhere refuses the blob
    for root as well, and touches no object already stored.
    """
    objects = repo.path / ".git" / "objects"
    for n in range(256):
        content = f"b: unstaged {n}\n".encode()
        fanout = objects / Blob.from_string(content).id.decode()[:2]
        if not fanout.exists():
            fanout.symlink_to(tmp_path / "gone")
            return content, fanout
    raise AssertionError("every object directory a candidate blob maps to is in use")


def _refused(*_args: Any, **_kwargs: Any) -> NoReturn:
    raise PermissionError("the volume refused it")


def _refuse_a_push(_refspec: bytes) -> NoReturn:
    raise GitopsRefusedError("the remote refused the push")


def _head_commit(repo_path: Path, ref: bytes = b"HEAD") -> tuple[bytes, dict[str, bytes]]:
    """The head commit's message, and every file in its tree with its content."""
    with Repo(str(repo_path)) as git:
        commit = git[git.refs[Ref(ref)]]
        assert isinstance(commit, Commit)
        files: dict[str, bytes] = {}
        for entry in iter_tree_contents(git.object_store, commit.tree):
            blob = git[entry.sha]
            assert isinstance(blob, Blob)
            files[entry.path.decode()] = blob.data
        return commit.message, files


def _assert_tree_is_head(repo: GitopsRepo) -> None:
    """The index and the working tree match HEAD exactly, with no untracked file."""
    status = porcelain.status(str(repo.path))
    assert status.staged == {"add": [], "delete": [], "modify": []}
    assert status.unstaged == []
    assert status.untracked == []


def _local_clone(tmp_path: Path) -> GitopsRepo:
    repo = GitopsRepo(local_path=str(tmp_path / "work"), push=False)
    repo.ensure()
    repo.publish({"seed.yaml": "seed: 1\n"}, message="seed")
    return repo


def _assert_next_write_lands_alone(repo: GitopsRepo) -> None:
    repo.publish({"next.yaml": "next: 1\n"}, message="write B")
    message, files = _head_commit(repo.path)
    assert message == b"write B"
    assert files == {"seed.yaml": b"seed: 1\n", "next.yaml": b"next: 1\n"}


def test_a_refused_commit_leaves_nothing_for_the_next_write(tmp_path: Path) -> None:
    repo = _local_clone(tmp_path)
    hook = _refuse_commits(repo)

    with pytest.raises(CommitError):
        repo.publish({"a.yaml": "a: 1\n", "seed.yaml": "seed: 2\n"}, message="write A")
    hook.unlink()

    _assert_tree_is_head(repo)
    assert not (repo.path / "a.yaml").exists()
    assert (repo.path / "seed.yaml").read_text() == "seed: 1\n"
    _assert_next_write_lands_alone(repo)


def test_a_refused_commit_is_not_pushed_by_the_next_write(tmp_path: Path) -> None:
    remote, branch = seeded_remote(tmp_path)
    repo = GitopsRepo(
        local_path=str(tmp_path / "work"), repo_url=remote.as_uri(), branch=branch, push=True
    )
    repo.ensure()
    hook = _refuse_commits(repo)

    with pytest.raises(CommitError):
        repo.publish({"a.yaml": "a: 1\n"}, message="write A")
    hook.unlink()

    _assert_tree_is_head(repo)
    assert repo.publish({"b.yaml": "b: 1\n"}, message="write B").pushed
    message, files = _head_commit(remote, f"refs/heads/{branch}".encode())
    assert message == b"write B"
    assert files == {"README": b"seed\n", "b.yaml": b"b: 1\n"}


@pytest.mark.parametrize("fails", ["the commit", "the index read"])
def test_a_batch_that_fails_to_land_leaves_nothing_for_the_next_write(
    tmp_path: Path, monkeypatch, fails: str
) -> None:
    repo = _local_clone(tmp_path)
    hook = _refuse_commits(repo)

    with monkeypatch.context() as broken:
        if fails == "the index read":
            broken.setattr(porcelain, "status", _refused)
        with pytest.raises((CommitError, PermissionError)), repo.batch("batch A"):
            repo.publish({"a.yaml": "a: 1\n"}, message="write A")
    hook.unlink()

    _assert_tree_is_head(repo)
    _assert_next_write_lands_alone(repo)


def test_a_write_that_fails_part_way_through_staging_leaves_nothing_staged(
    tmp_path: Path,
) -> None:
    repo = _local_clone(tmp_path)

    # x.yaml is written and staged first, then x.yaml/y.yaml cannot have a directory.
    with pytest.raises(FileExistsError):
        repo.publish({"x.yaml": "x: 1\n", "x.yaml/y.yaml": "y: 1\n"}, message="write A")

    _assert_tree_is_head(repo)
    _assert_next_write_lands_alone(repo)


def test_a_file_written_but_never_staged_is_not_left_in_the_tree(tmp_path: Path) -> None:
    repo = _local_clone(tmp_path)
    unstaged, refused = _refuse_a_blob(repo, tmp_path)

    try:
        with pytest.raises(OSError):
            repo.publish({"a.yaml": "a: 1\n", "b.yaml": unstaged.decode()}, message="write A")
    finally:
        refused.unlink()

    _assert_tree_is_head(repo)
    assert not (repo.path / "a.yaml").exists()
    assert not (repo.path / "b.yaml").exists()
    _assert_next_write_lands_alone(repo)


def test_a_batch_write_that_fails_part_way_leaves_nothing_in_the_tree(tmp_path: Path) -> None:
    repo = _local_clone(tmp_path)
    unstaged, refused = _refuse_a_blob(repo, tmp_path)

    try:
        with pytest.raises(OSError), repo.batch("batch A"):
            repo.publish({"a.yaml": "a: 1\n"}, message="write A")
            repo.publish({"b.yaml": unstaged.decode()}, message="write B")
    finally:
        refused.unlink()

    _assert_tree_is_head(repo)
    assert not (repo.path / "a.yaml").exists()
    assert not (repo.path / "b.yaml").exists()
    _assert_next_write_lands_alone(repo)


@pytest.mark.parametrize("batched", [False, True], ids=["a publish", "a batch"])
@pytest.mark.parametrize(
    ("rollback_of", "stops_at"),
    [
        ("a review", "update_ref"),
        ("a review", "reset"),
        ("a refused commit", "reset"),
        ("a refused push", "reset"),
    ],
)
def test_a_failed_rollback_holds_the_clone_until_it_is_put_right(
    tmp_path: Path, monkeypatch, rollback_of: str, stops_at: str, batched: bool
) -> None:
    """The next write answers that it's held, then that it's put right, and then lands."""
    remote, main = seeded_remote(tmp_path)
    repo = GitopsRepo(
        local_path=str(tmp_path / "work"),
        repo_url=remote.as_uri(),
        branch=main,
        push=True,
        attach_retry_seconds=7.0,
    )
    repo.ensure()
    seed = repo.head_revision()
    ran: list[bool] = []

    def write_b() -> None:
        with repo.batch("write B") if batched else nullcontext():
            ran.append(True)
            repo.publish({"b.yaml": "b: 1\n"}, message="write B")

    with monkeypatch.context() as broken:
        broken.setattr(porcelain, stops_at, _refused)
        if rollback_of == "a refused commit":
            broken.setattr(repo, "_commit", _refused)
        if rollback_of == "a refused push":
            broken.setattr(repo, "_push_refspec", _refuse_a_push)
        branch = "review/a" if rollback_of == "a review" else None
        with pytest.raises(PermissionError):
            repo.publish({"a.yaml": "a: 1\n"}, message="write A", branch=branch)

    repo.next_attach_seconds = 90.0
    with no_reset(), pytest.raises(GitopsUnavailableError) as held:
        write_b()
    assert held.value.unrecovered
    assert held.value.retry_after_seconds == 7
    with pytest.raises(GitopsPutBackError) as put_back:
        write_b()
    assert put_back.value.head == repo.head_revision() == seed
    assert ran == ([] if batched else [True, True])
    write_b()

    message, files = _head_commit(remote, f"refs/heads/{main}".encode())
    assert message.startswith(b"write B")
    assert files == {"README": b"seed\n", "b.yaml": b"b: 1\n"}
    _assert_tree_is_head(repo)


def test_a_clone_is_settled_only_once_a_failed_rollback_is_undone(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _local_clone(tmp_path)
    with monkeypatch.context() as broken:
        broken.setattr(porcelain, "reset", _refused)
        with pytest.raises(PermissionError):
            repo.publish({"a.yaml": "a: 1\n"}, message="write A", branch="review/a")

    with no_reset(), repo.settled() as while_held:
        pass
    with repo.settled() as once_undone:
        pass

    assert (while_held, once_undone) == (False, True)


@pytest.mark.parametrize("caught", [True, False])
@pytest.mark.parametrize("stops_at", ["update_ref", "reset"])
def test_a_batch_lands_nothing_of_a_write_whose_rollback_failed(
    tmp_path: Path, monkeypatch, stops_at: str, caught: bool
) -> None:
    repo = _local_clone(tmp_path)
    refused = pytest.raises(PermissionError)
    in_block, outside = (refused, nullcontext()) if caught else (nullcontext(), refused)

    with outside, repo.batch("batch A"), in_block, monkeypatch.context() as broken:
        broken.setattr(porcelain, stops_at, _refused)
        repo.publish({"a.yaml": "a: 1\n"}, message="write A", branch="review/a")

    if not caught:
        with pytest.raises(GitopsPutBackError):
            repo.publish({"next.yaml": "next: 1\n"}, message="write B")
    _assert_next_write_lands_alone(repo)
    _assert_tree_is_head(repo)
