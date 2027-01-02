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


@pytest.mark.parametrize(
    ("damaged", "content", "remote_set"),
    [
        ("config", None, True),
        ("config", b"[core\n", True),
        ("HEAD", None, True),
        ("HEAD", b"", False),
        ("HEAD", b"junk", False),
    ],
    ids=["config-no-permission", "config-half-written", "head-no-permission", "empty", "junk"],
)
def test_a_clone_that_cannot_be_opened_is_held_until_it_can(
    tmp_path: Path, damaged: str, content: bytes | None, remote_set: bool
) -> None:
    if content is None and os.geteuid() == 0:
        pytest.skip("root reads a file with no permissions")
    remote, branch = seeded_remote(tmp_path)
    url = str(remote) if remote_set else ""
    _repo(tmp_path, str(remote), branch=branch).ensure()
    target = tmp_path / "deploy" / ".git" / damaged
    whole = target.read_bytes()
    if content is None:
        target.chmod(0o000)
    else:
        target.write_bytes(content)

    try:
        with pytest.raises((OSError, ValueError)):
            GitCrud(_repo(tmp_path, url, branch=branch))
        repo = _repo(tmp_path, url, branch=branch)
        GitCrud(repo, wait_for_clone=True)
        assert repo.held
        with pytest.raises(GitopsUnavailableError):
            repo.require_attached()
    finally:
        target.chmod(0o644)

    target.write_bytes(whole)
    repo.ensure()
    repo.release()
    assert repo.attached
    assert (repo.path / "README").read_text(encoding="utf-8") == "seed\n"


def test_a_repo_held_since_start_is_recovered_when_it_is_taken_up(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    repo = _repo(tmp_path, str(remote))
    repo.path.mkdir()
    porcelain.init(str(repo.path))
    # What a process killed in the first write to an empty deploy repo leaves.
    (repo.path / "killed.yaml").write_text("a: 1\n", encoding="utf-8")
    porcelain.add(str(repo.path), paths=[str(repo.path / "killed.yaml")])
    (repo.path / ".git" / "dfe-unfinished-write").write_text(
        "take off \nkilled.yaml", encoding="utf-8"
    )
    GitCrud(repo, wait_for_clone=True)
    assert repo.held

    remote.mkdir()
    porcelain.init(str(remote), bare=True)
    repo.ensure()

    assert not (repo.path / "killed.yaml").exists()
    assert porcelain.status(str(repo.path)).staged == {"add": [], "delete": [], "modify": []}


def test_a_failed_try_is_logged_each_time_its_cause_changes(
    tmp_path: Path, audit_events: list[dict[str, Any]]
) -> None:
    quoted = "no section: url = https://bot:s3cret-value@forge.example/d.git"
    causes = ["forge down", "forge down", quoted, "forge down"]
    left = iter(causes)

    async def attempt() -> None:
        if (cause := next(left, None)) is not None:
            raise GitopsRemoteError(cause)

    async def sleep(_seconds: float) -> None:
        return

    asyncio.run(until_done(_repo(tmp_path, "unused"), attempt, sleep=sleep))

    told = [e["error"] for e in audit_events if e["event"] == "Deploy repo still not attached"]
    redacted = "no section: url = https://***@forge.example/d.git"
    assert told == ["forge down", redacted, "forge down"]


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
