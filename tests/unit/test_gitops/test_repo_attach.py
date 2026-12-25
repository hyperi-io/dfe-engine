#  Project:      dfe-engine
#  File:         tests/unit/test_gitops/test_repo_attach.py
#  Purpose:      A deploy clone that is missing, half made or unreadable
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What a repo that is not there yet may do, and how a clone that failed recovers."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from dulwich import porcelain

from dfe_engine.gitcrud.attach import until_done
from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitops.repo import GitopsRemoteError, GitopsRepo, GitopsUnavailableError
from tests.support.deploy_remote import seeded_remote


def _repo(tmp_path: Path, url: str, branch: str = "master", **kwargs) -> GitopsRepo:
    return GitopsRepo(local_path=str(tmp_path / "deploy"), repo_url=url, branch=branch, **kwargs)


def test_a_clone_that_fails_is_not_attached_and_the_next_one_recovers(
    tmp_path: Path,
) -> None:
    remote, branch = seeded_remote(tmp_path)
    repo = _repo(tmp_path, str(remote), branch="not-yet")
    # A mounted volume is there already, so dulwich removes nothing when a clone fails.
    repo.path.mkdir()

    with pytest.raises(GitopsRemoteError):
        repo.ensure()
    assert not repo.attached

    porcelain.push(str(tmp_path / "seed"), str(remote), f"{branch}:refs/heads/not-yet".encode())
    repo.ensure()

    assert repo.attached
    assert (repo.path / "README").is_file()


def test_a_clone_left_half_made_by_a_killed_process_is_made_again(
    tmp_path: Path,
) -> None:
    remote, branch = seeded_remote(tmp_path)
    repo = _repo(tmp_path, str(remote), branch=branch)
    staging = repo.path / ".clone-staging"
    staging.mkdir(parents=True)
    porcelain.init(str(staging))
    (repo.path / "README").write_text("half\n", encoding="utf-8")

    assert not repo.attached
    repo.ensure()

    assert repo.attached
    assert (repo.path / "README").read_text(encoding="utf-8") == "seed\n"
    assert not staging.exists()


@pytest.mark.parametrize(
    ("remote_holds", "attached", "tree"),
    [
        ("a commit", True, ["README"]),
        ("nothing", True, []),
        ("unreachable", False, []),
    ],
    ids=["half-clone", "empty-deploy-repo", "remote-down"],
)
def test_a_clone_with_no_commit_is_judged_by_its_remote(
    tmp_path: Path, remote_holds: str, attached: bool, tree: list[str]
) -> None:
    remote = tmp_path / "remote.git"
    if remote_holds == "a commit":
        seeded_remote(tmp_path)
    elif remote_holds == "nothing":
        remote.mkdir()
        porcelain.init(str(remote), bare=True)
    repo = _repo(tmp_path, str(remote))
    repo.path.mkdir()
    porcelain.init(str(repo.path))

    GitCrud(repo, wait_for_clone=True)

    assert repo.attached is attached
    assert sorted(p.name for p in repo.path.iterdir() if p.name != ".git") == tree


def test_two_clones_at_once_leave_one_whole_tree(tmp_path: Path) -> None:
    remote, branch = seeded_remote(tmp_path)
    repo = _repo(tmp_path, str(remote), branch=branch)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for done in [pool.submit(repo.ensure) for _ in range(2)]:
            done.result()

    assert (repo.path / "README").is_file()
    assert not (repo.path / ".clone-staging").exists()


@pytest.mark.parametrize(
    "operation", ["refresh", "head_revision", "branch_heads", "require_attached"]
)
def test_a_repo_that_was_never_cloned_refuses(tmp_path: Path, operation: str) -> None:
    repo = _repo(tmp_path, str(tmp_path / "nowhere.git"))

    with pytest.raises(GitopsUnavailableError):
        getattr(repo, operation)()


def test_an_existing_clone_that_cannot_be_read_stops_the_caller(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads a file with no permissions")
    remote, branch = seeded_remote(tmp_path)
    repo = _repo(tmp_path, str(remote), branch=branch)
    repo.ensure()
    config = repo.path / ".git" / "config"
    config.chmod(0o000)

    try:
        with pytest.raises(OSError):
            repo.ensure()
    finally:
        config.chmod(0o644)


def test_a_failed_try_is_logged_each_time_its_cause_changes(
    tmp_path: Path, audit_events: list[dict[str, Any]]
) -> None:
    causes = ["forge down", "forge down", "no password", "forge down"]
    left = iter(causes)

    async def attempt() -> None:
        if (cause := next(left, None)) is not None:
            raise GitopsRemoteError(cause)

    async def sleep(_seconds: float) -> None:
        return

    asyncio.run(until_done(_repo(tmp_path, "unused"), attempt, sleep=sleep))

    told = [e["error"] for e in audit_events if e["event"] == "Deploy repo still not attached"]
    assert told == ["forge down", "no password", "forge down"]


def test_the_wait_between_tries_doubles_to_the_longest(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        "unused",
        attach_retry_seconds=10.0,
        attach_retry_max_seconds=40.0,
    )
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    async def attempt() -> None:
        if len(waits) < 5:
            raise GitopsRemoteError("forge down")

    asyncio.run(until_done(repo, attempt, sleep=sleep))

    # Jitter takes each wait to between half of its step and the whole of it.
    steps = [10.0, 20.0, 40.0, 40.0, 40.0]
    assert [step / 2 <= wait <= step for wait, step in zip(waits, steps, strict=True)] == [
        True
    ] * len(steps)
    with pytest.raises(GitopsUnavailableError) as held:
        repo.require_attached()
    assert held.value.retry_after_seconds == 40
