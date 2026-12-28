#  Project:      dfe-engine
#  File:         tests/unit/test_gitops/test_repo_recovery.py
#  Purpose:      A clone left by a killed write takes the next one
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A real process is killed part way through a write, and the server starts again."""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.factory import build_gitcrud
from dfe_engine.gitops.repo import GitopsIgnoredPathError, GitopsRepo, GitopsUnavailableError
from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.settings import GitopsSettings
from tests.support.deploy_remote import remote_files, seeded_remote

_POLICIES = ("governance/policies/",)
_ROOT = Path(__file__).resolve().parents[3]

as_a_user = pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read-only directory")


def _killed(clone: Path, branch: str, point: str, remote: str = "-") -> None:
    """Write one feed in a process of its own, killed at *point*."""
    child = [sys.executable, "-m", "tests.support.killed_write"]
    killed = subprocess.run(
        [*child, remote, str(clone), branch, point],
        cwd=_ROOT,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr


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
    _killed(clone, branch, point, str(remote))

    crud = _started(clone, branch, str(remote))

    assert crud.list("policies") == []
    crud.put_many([("policies", "next", {"type": "x"})], "t", "cfg: next")
    assert remote_files(remote, _POLICIES) == {"governance/policies/next.yaml"}


def test_a_killed_review_is_off_main_with_no_remote_to_say_so(tmp_path: Path):
    clone = tmp_path / "deploy"
    crud = _started(clone, "main")
    crud.put_many([("policies", "first", {"type": "x"})], "t", "cfg: first")
    main = crud.repo.head_revision()
    _killed(clone, "main", "review")
    assert crud.repo.head_revision() != main

    crud = _started(clone, "main")

    assert crud.repo.head_revision() == main
    assert crud.list("policies") == ["first"]


@as_a_user
def test_a_clone_that_cannot_be_put_right_serves_nothing_until_it_is(tmp_path: Path):
    clone = tmp_path / "deploy"
    _started(clone, "main").put_many([("policies", "first", {"type": "x"})], "t", "cfg: first")
    _killed(clone, "main", "staged")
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
