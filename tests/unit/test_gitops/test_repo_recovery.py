#  Project:      dfe-engine
#  File:         tests/unit/test_gitops/test_repo_recovery.py
#  Purpose:      A clone left by a killed write takes the next one
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A real process is killed part way through a write, and the server starts again."""

import os
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

import pytest
from dulwich import porcelain

from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.factory import build_gitcrud
from dfe_engine.gitops.repo import (
    GitopsIgnoredPathError,
    GitopsRefusedError,
    GitopsRepo,
    GitopsUnavailableError,
)
from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.settings import GitopsSettings
from tests.support.deploy_remote import remote_files, seeded_remote
from tests.support.killed_write import kill_a_write

_POLICIES = ("governance/policies/",)

as_a_user = pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read-only directory")


def _empty_pair(tmp_path: Path) -> tuple[Path, Path]:
    """A remote with no commit, and its clone, which was made before it had a remote."""
    remote, clone = tmp_path / "remote.git", tmp_path / "deploy"
    porcelain.init(str(remote), bare=True)
    GitopsRepo(local_path=str(clone)).ensure()
    return remote, clone


def _batch(crud: GitCrud, batched: bool) -> AbstractContextManager[None]:
    return crud.batch("cfg: batch") if batched else nullcontext()


def _started(clone: Path, branch: str, remote: str = "") -> GitCrud:
    settings = GitopsSettings(
        enabled=True, local_path=str(clone), repo_url=remote, branch=branch, push=bool(remote)
    )
    crud = build_gitcrud(settings, tls=OutboundTls())
    assert crud is not None
    return crud


@pytest.mark.parametrize("point", ["staged", "locked", "committed", "review"])
def test_a_killed_write_is_undone_at_the_next_start(tmp_path: Path, point: str):
    remote, branch = seeded_remote(tmp_path)
    clone = tmp_path / "deploy"
    kill_a_write(clone, branch, point, str(remote))

    crud = _started(clone, branch, str(remote))

    assert crud.list("policies") == []
    crud.put_many([("policies", "next", {"type": "x"})], "t", "cfg: next")
    assert remote_files(remote, _POLICIES) == {"governance/policies/next.yaml"}


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("landed", [True, False])
def test_a_recovery_names_the_edits_it_puts_back(tmp_path: Path, landed: bool, staged: bool):
    remote, branch = seeded_remote(tmp_path)
    clone = tmp_path / "deploy"
    kill_a_write(clone, branch, "committed", str(remote))
    if landed:
        porcelain.push(str(clone), str(remote), f"{branch}:{branch}".encode())
    repo = GitopsRepo(local_path=str(clone), repo_url=str(remote), branch=branch, push=True)
    held = {os.fsdecode(path) for path in porcelain.ls_files(str(clone))}
    mine = sorted(held - remote_files(remote, _POLICIES))[0]
    (clone / mine).write_text("by hand", encoding="utf-8")
    if staged:
        porcelain.add(str(clone), [str(clone / mine)])

    recovered = repo.recover_unfinished(ask_remote=True)

    assert (recovered.taken_off is None) is landed
    assert mine in recovered.paths
    assert (clone / mine).read_text(encoding="utf-8") != "by hand"


@pytest.mark.parametrize("point", ["committed", "batched"])
def test_a_commit_the_remote_never_got_is_not_shown(tmp_path: Path, point: str):
    remote, branch = seeded_remote(tmp_path)
    clone = tmp_path / "deploy"
    kill_a_write(clone, branch, point, str(remote))
    aside = remote.rename(tmp_path / "unreachable")

    crud = _started(clone, branch, str(remote))

    assert crud.list("policies") == []
    aside.rename(remote)
    crud.put_many([("policies", "next", {"type": "x"})], "t", "cfg: next")
    assert remote_files(remote, _POLICIES) == {"governance/policies/next.yaml"}


def test_a_first_commit_the_remote_never_got_is_not_kept(tmp_path: Path):
    remote, clone = _empty_pair(tmp_path)
    kill_a_write(clone, "main", "committed", str(remote))

    crud = _started(clone, "main", str(remote))

    assert crud.repo.head_revision() is None
    assert crud.list("policies") == []
    crud.put_many([("policies", "next", {"type": "x"})], "t", "cfg: next")
    assert remote_files(remote, _POLICIES, "main") == {"governance/policies/next.yaml"}


def test_a_write_killed_as_it_is_made_again_keeps_the_commit_that_beat_it(tmp_path: Path):
    remote, branch = seeded_remote(tmp_path)
    clone = tmp_path / "deploy"
    kill_a_write(clone, branch, "again", str(remote))
    remote.rename(tmp_path / "unreachable")

    crud = _started(clone, branch, str(remote))

    assert crud.list("policies") == ["peer"]


def test_a_commit_on_top_of_a_killed_write_is_kept(tmp_path: Path):
    remote, branch = seeded_remote(tmp_path)
    clone = tmp_path / "deploy"
    kill_a_write(clone, branch, "committed", str(remote))
    remote.rename(tmp_path / "unreachable")
    porcelain.commit(str(clone), message=b"by hand", author=b"t <t@t>", committer=b"t <t@t>")

    crud = _started(clone, branch, str(remote))

    assert crud.list("policies") == ["killed"]


def test_a_head_an_older_engine_noted_is_left_alone(tmp_path: Path):
    clone = tmp_path / "deploy"
    crud = _started(clone, "main")
    crud.put_many([("policies", "first", {"type": "x"})], "t", "cfg: first")
    head = crud.repo.head_revision()
    assert head is not None
    (clone / ".git" / "dfe-unfinished-write").write_text(f"{head}\nx.yaml", encoding="utf-8")

    assert _started(clone, "main").repo.head_revision() == head


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_a_push_that_fails_leaves_nothing_to_undo(
    tmp_path: Path, monkeypatch, empty: bool, batched: bool
):
    if empty:
        (remote, clone), branch = _empty_pair(tmp_path), "main"
    else:
        (remote, branch), clone = seeded_remote(tmp_path), tmp_path / "deploy"
    crud = _started(clone, branch, str(remote))
    crud.repo.ensure()
    before = crud.repo.head_revision()

    def refused(refspec: bytes) -> None:
        raise GitopsRefusedError("the remote refused the push")

    with monkeypatch.context() as down:
        down.setattr(crud.repo, "_push_refspec", refused)
        with pytest.raises(GitopsRefusedError), _batch(crud, batched):
            crud.put_many([("policies", "lost", {"type": "x"})], "t", "cfg: lost")

    assert crud.repo.head_revision() == before
    assert not (clone / ".git" / "dfe-unfinished-write").exists()
    assert crud.list("policies") == []


def test_a_killed_review_is_off_main_with_no_remote_to_say_so(tmp_path: Path):
    clone = tmp_path / "deploy"
    crud = _started(clone, "main")
    crud.put_many([("policies", "first", {"type": "x"})], "t", "cfg: first")
    main = crud.repo.head_revision()
    kill_a_write(clone, "main", "review")
    assert crud.repo.head_revision() != main

    crud = _started(clone, "main")

    assert crud.repo.head_revision() == main
    assert crud.list("policies") == ["first"]


@as_a_user
def test_a_clone_that_cannot_be_put_right_serves_nothing_until_it_is(tmp_path: Path):
    clone = tmp_path / "deploy"
    _started(clone, "main").put_many([("policies", "first", {"type": "x"})], "t", "cfg: first")
    kill_a_write(clone, "main", "staged")
    (clone / ".git").chmod(0o500)
    try:
        crud = _started(clone, "main")
        with pytest.raises(GitopsUnavailableError):
            crud.put_many([("policies", "next", {"type": "x"})], "t", "cfg: next")
        with pytest.raises(OSError):
            crud.repo.ensure()
    finally:
        (clone / ".git").chmod(0o700)

    crud.repo.ensure()
    crud.repo.release()

    assert crud.list("policies") == ["first"]


@as_a_user
def test_a_refresh_that_stops_part_way_is_done_again(tmp_path: Path):
    remote, branch = seeded_remote(tmp_path)
    writer = _started(tmp_path / "writer", branch, str(remote))
    writer.put_many([("policies", "core", {"type": "old"})], "t", "cfg: old")
    reader = _started(tmp_path / "reader", branch, str(remote))
    writer.put_many([("policies", "core", {"type": "new"})], "t", "cfg: new")
    held = tmp_path / "reader" / "governance" / "policies"
    (held / "core.yaml").chmod(0o400)
    held.chmod(0o500)
    try:
        with pytest.raises(OSError):
            reader.repo.refresh()
    finally:
        held.chmod(0o700)

    reader.repo.refresh()

    assert reader.get("policies", "core") == {"type": "new"}
    assert reader.repo.head_revision() == writer.repo.head_revision()


def test_a_write_git_would_ignore_in_part_lands_none_of_it(tmp_path: Path):
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"))
    repo.ensure()
    repo.publish({".gitignore": "skip-*\n"}, "cfg: ignore")
    head = repo.head_revision()

    with pytest.raises(GitopsIgnoredPathError, match=r"skip-me\.yaml"):
        repo.publish({"a/kept.yaml": "v: 1\n", "a/skip-me.yaml": "v: 1\n"}, "cfg: both")

    assert repo.head_revision() == head
    assert not (repo.path / "a" / "kept.yaml").exists()
    assert not (repo.path / "a" / "skip-me.yaml").exists()
