#  Project:      dfe-engine
#  File:         tests/unit/test_gitops/test_review_branch_files.py
#  Purpose:      What review branches not yet merged would change in a deploy-repo directory
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""``GitopsRepo.review_branch_files`` reads each review branch against its merge base.

A pushing clone reads the remote's branches, as every replica's reviews live there,
and any other clone reads its own.
"""

import time
from functools import partial
from pathlib import Path

import pytest
from dulwich import porcelain
from dulwich.objects import Blob, Commit, Tree
from dulwich.refs import Ref
from dulwich.repo import Repo
from support.deploy_remote import seeded_remote

from dfe_engine.gitops.branch_history import DamagedHistoryError
from dfe_engine.gitops.repo import DamagedReviewError, GitopsRepo, ReviewBranchFile
from tests.support.present import present


def _local(tmp_path: Path) -> GitopsRepo:
    repo = GitopsRepo(local_path=str(tmp_path / "work"), push=False)
    repo.ensure()
    repo.publish({"config/hunts/a.yaml": "a: 1\n", "config/hunts/b.yaml": "b: 1\n"}, "seed")
    return repo


def _pushing(tmp_path: Path, name: str, remote: Path, branch: str) -> GitopsRepo:
    repo = GitopsRepo(
        local_path=str(tmp_path / name), repo_url=str(remote), branch=branch, push=True
    )
    repo.ensure()
    return repo


def test_a_review_branch_lists_the_files_it_changes_beside_their_base(tmp_path):
    repo = _local(tmp_path)
    repo.publish(
        {"config/hunts/a.yaml": "a: 2\n", "config/hunts/c.yaml": "c: 1\n"},
        "r",
        branch="dfe/hunt/x/1",
    )

    assert repo.review_branch_files("config/hunts") == [
        ReviewBranchFile(
            branch="dfe/hunt/x/1", name="a.yaml", content="a: 2\n", base_content="a: 1\n"
        ),
        ReviewBranchFile(branch="dfe/hunt/x/1", name="c.yaml", content="c: 1\n", base_content=None),
    ]


def test_a_change_main_took_after_the_branch_is_not_the_branchs(tmp_path):
    repo = _local(tmp_path)
    repo.publish({"config/hunts/a.yaml": "a: 2\n"}, "r", branch="dfe/hunt/x/1")
    repo.publish({"config/hunts/b.yaml": "b: 2\n"}, "main moves on")

    assert [f.name for f in repo.review_branch_files("config/hunts")] == ["a.yaml"]


def test_a_branch_main_merged_is_not_waiting_whatever_main_did_since(tmp_path):
    repo = _local(tmp_path)
    repo.publish({"config/hunts/a.yaml": "a: 2\n"}, "r", branch="dfe/hunt/x/1")
    porcelain.merge(str(repo.path), b"dfe/hunt/x/1", author=b"t <t@t>", committer=b"t <t@t>")
    unmerged: list[str] = []

    for content in ("a: 2\n", "a: 3\n"):
        repo.publish({"config/hunts/a.yaml": content}, "main")
        assert repo.review_branch_files("config/hunts", unmerged=unmerged.append) == []
        assert repo.review_branch_files("config/hunts") == []
    assert unmerged == []


def _commit(
    repo: GitopsRepo,
    minutes: int,
    content: str | None,
    *,
    branch: str | None = None,
    name: str = "config/hunts/c.yaml",
) -> None:
    """Commit *name*, or its removal, *minutes* from now, on main or *branch*."""
    main = porcelain.active_branch(str(repo.path))
    if branch is not None:
        porcelain.checkout(str(repo.path), branch)
    file = repo.path / name
    if content is None:
        porcelain.remove(str(repo.path), paths=[str(file)])
    else:
        file.write_text(content, encoding="utf-8", newline="\n")
        porcelain.add(str(repo.path), paths=[str(file)])
    porcelain.commit(
        str(repo.path),
        message=b"by hand",
        author=b"t <t@t>",
        committer=b"t <t@t>",
        commit_timestamp=time.time() + 60 * minutes,
    )
    if branch is not None:
        porcelain.checkout(str(repo.path), main)


@pytest.mark.parametrize(
    ("then", "waits"),
    [
        pytest.param([], True, id="open or closed"),
        pytest.param(["c: 1\n"], False, id="squashed"),
        pytest.param(["c: 1\n", "c: 2\n"], True, id="squashed then edited"),
        pytest.param(["c: 1\n", None], True, id="squashed then deleted"),
        pytest.param(["c: 3\n"], True, id="another change to the file"),
    ],
)
def test_a_review_main_took_as_a_new_commit_is_merged_while_main_holds_it(tmp_path, then, waits):
    """A squash leaves a head main's history never holds, so main's own files tell."""
    repo = _local(tmp_path)
    repo.publish({"config/hunts/c.yaml": "c: 1\n"}, "r", branch="dfe/hunt/c/1")
    for minutes, content in enumerate(then, start=1):
        _commit(repo, minutes, content)

    files = repo.review_branch_files("config/hunts")

    assert [f.name for f in files] == (["c.yaml"] if waits else [])


def _once_on_main(repo: GitopsRepo, name: str, before: str, after: str) -> None:
    """Main takes *after* in a commit of its own, then goes back to *before*."""
    _commit(repo, 1, after, name=name)
    _commit(repo, 2, before, name=name)


def _once_on_a_branch_main_merged(repo: GitopsRepo, name: str, before: str, after: str) -> None:
    """Main merges a branch that once held *after* and ends on *before*."""
    porcelain.branch_create(str(repo.path), "work")
    _commit(repo, 1, after, branch="work", name=name)
    _commit(repo, 2, before, branch="work", name=name)
    porcelain.merge(str(repo.path), b"work", no_ff=True, author=b"t <t@t>", committer=b"t <t@t>")


@pytest.mark.parametrize("once_held", [_once_on_main, _once_on_a_branch_main_merged])
@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("config/hunts/c.yaml", "customers: [ours]\n", "customers: [ours, theirs]\n"),
        (
            "config/hunts/c.yaml",
            "customer_tenant_ids: {ours: [t-1]}\n",
            "customer_tenant_ids: {ours: [t-1, t-2]}\n",
        ),
        ("governance/rbac/accounts/c.yaml", "password_hash: a\n", "password_hash: b\n"),
    ],
    ids=["a hunt's orgs", "a tenant id", "an account"],
)
def test_a_review_of_what_main_once_held_still_waits(tmp_path, once_held, name, before, after):
    """Merging the branch would bring back what main took out."""
    repo = _local(tmp_path)
    repo.publish({name: before}, "seed")
    repo.publish({name: after}, "r", branch="dfe/hunt/c/1")
    once_held(repo, name, before, after)

    [change] = repo.review_branch_files(name.rpartition("/")[0])

    assert (change.content, change.base_content) == (after, before)


def test_a_file_main_already_holds_is_not_waiting_beside_one_it_does_not(tmp_path):
    repo = _local(tmp_path)
    repo.publish({"config/hunts/a.yaml": "a: 2\n"}, "one", branch="dfe/hunt/c/1")
    _commit(repo, 0, "c: 1\n", branch="dfe/hunt/c/1")
    _commit(repo, 1, "c: 1\n")

    assert [f.name for f in repo.review_branch_files("config/hunts")] == ["a.yaml"]


def test_a_file_main_held_before_the_review_does_not_merge_it(tmp_path):
    repo = _local(tmp_path)
    porcelain.branch_create(str(repo.path), "dfe/hunt/older/1")
    _commit(repo, -90, "c: 9\n", branch="dfe/hunt/older/1")
    _commit(repo, -60, "c: 1\n")
    _commit(repo, -30, None)
    repo.publish({"config/hunts/c.yaml": "c: 1\n"}, "again", branch="dfe/hunt/c/2")

    assert [f.content for f in repo.review_branch_files("config/hunts")] == ["c: 1\n", "c: 9\n"]


def test_a_review_main_was_merged_into_starts_from_that_main_whatever_the_clocks_said(tmp_path):
    repo = _local(tmp_path)
    path, main, review = str(repo.path), porcelain.active_branch(str(repo.path)), "dfe/hunt/x/1"
    _commit(repo, 45, "c: 1\n")
    porcelain.branch_create(path, review)
    _commit(repo, 100, "x: 1\n", branch=review, name="config/hunts/x.yaml")
    _commit(repo, 40, "c: 2\n")
    _commit(repo, 50, "c: 3\n")
    porcelain.checkout(path, review)
    porcelain.merge(path, main, author=b"t <t@t>", committer=b"t <t@t>")
    porcelain.checkout(path, main)

    [change] = repo.review_branch_files("config/hunts")

    assert (change.name, change.base) == ("x.yaml", repo.head_revision())


@pytest.mark.parametrize("squashed", [False, True], ids=["waiting", "squashed"])
def test_a_restore_of_old_content_is_taken_only_once_main_writes_it(tmp_path, squashed):
    """A side line cut before the edit holds the old file without having written it."""
    repo = _local(tmp_path)
    path, file, review = str(repo.path), "config/hunts/c.yaml", "dfe/hunt/c/1"
    repo.publish({file: "c: 1\n"}, "seed")
    porcelain.branch_create(path, "side")
    _commit(repo, 1, "x: 1\n", branch="side", name="config/hunts/x.yaml")
    repo.publish({file: "c: 2\n"}, "edit")
    base = present(repo.head_revision()).encode()
    repo.publish({file: "c: 1\n"}, "r", branch=review)
    porcelain.merge(path, b"side", no_ff=True, author=b"t <t@t>", committer=b"t <t@t>")
    if squashed:
        repo.publish({file: "c: 1\n"}, "squash")
    heads = repo.branch_heads()

    with repo.history(heads) as history:
        taken = history.has_taken(heads.refs[f"refs/heads/{review}".encode()], base, [file])

    assert taken is squashed


def _damage(repo: GitopsRepo, sha: bytes, damage: str) -> None:
    """Lose the loose object *sha*, or leave it torn."""
    name = sha.decode()
    file = repo.path / ".git" / "objects" / name[:2] / name[2:]
    file.chmod(0o644)
    if damage == "missing":
        file.unlink()
    else:
        file.write_bytes(b"torn")


@pytest.mark.parametrize("damage", ["missing", "torn"])
@pytest.mark.parametrize("damaged", ["commit", "tree"])
def test_only_a_listing_goes_on_without_a_damaged_review(tmp_path, damaged, damage):
    repo = _local(tmp_path)
    for name in ("x", "y"):
        repo.publish({f"config/hunts/{name}.yaml": "a: 2\n"}, "r", branch=f"dfe/hunt/{name}/1")
    heads = repo.branch_heads()
    head = heads.refs[b"refs/heads/dfe/hunt/x/1"]
    with Repo(str(repo.path)) as git:
        commit = git[head]
        assert isinstance(commit, Commit)
        tree = commit.tree
    _damage(repo, head if damaged == "commit" else tree, damage)

    read = partial(
        repo.review_branch_files,
        "config/hunts",
        heads=heads,
        unmerged=lambda _branch: None,
        deletions=True,
    )
    with pytest.raises(DamagedReviewError, match="dfe/hunt/x/1"):
        read()
    files = read(leave_out_damaged=True)
    listed = repo.heads_among(heads.refs)
    unmerged = repo.unmerged_branches(heads, lambda _branch: True)
    with repo.history(heads) as history:
        taken = history.has_taken(head, heads.tracked, ["config/hunts/x.yaml"])

    assert [(f.branch, f.name) for f in files] == [("dfe/hunt/y/1", "y.yaml")]
    assert [branch.name for branch in unmerged] == ["dfe/hunt/y/1"]
    assert b"refs/heads/dfe/hunt/y/1" in listed.refs
    assert taken is False


@pytest.mark.parametrize("damage", ["missing", "torn"])
@pytest.mark.parametrize("damaged", ["blob", "tree"])
def test_no_version_is_found_past_a_damaged_one(tmp_path, damaged, damage):
    repo = _local(tmp_path)
    file = "config/auth.yaml"
    commits: list[bytes] = []
    for content in ("ok: 1\n", "bad: 2\n", "bad: 3\n"):
        repo.publish({file: content}, "edit")
        commits.append(present(repo.head_revision()).encode())
    with Repo(str(repo.path)) as git:
        middle = git[commits[1]]
        assert isinstance(middle, Commit)
        tree = middle.tree
    _damage(repo, Blob.from_string(b"bad: 2\n").id if damaged == "blob" else tree, damage)

    with (
        repo.history(repo.branch_heads()) as history,
        pytest.raises(DamagedHistoryError, match=commits[1].decode()[:12]),
    ):
        history.nearest_that_load(file, lambda text: text if text.startswith("ok") else None)


def test_a_branch_outside_the_review_prefix_is_not_a_review(tmp_path):
    repo = _local(tmp_path)
    repo.publish({"config/hunts/a.yaml": "a: 2\n"}, "r", branch="feature/x")

    assert repo.review_branch_files("config/hunts") == []


def test_a_pushing_clone_reads_a_review_another_replica_pushed(tmp_path):
    remote, branch = seeded_remote(tmp_path)
    writer = _pushing(tmp_path, "a", remote, branch)
    reader = _pushing(tmp_path, "b", remote, branch)
    writer.publish({"config/hunts/a.yaml": "a: 2\n"}, "r", branch="dfe/hunt/x/1")

    assert [(f.branch, f.name) for f in reader.review_branch_files("config/hunts")] == [
        ("dfe/hunt/x/1", "a.yaml")
    ]


def test_deleting_a_review_on_the_remote_releases_it_from_every_clone(tmp_path):
    remote, branch = seeded_remote(tmp_path)
    writer = _pushing(tmp_path, "a", remote, branch)
    writer.publish({"config/hunts/a.yaml": "a: 2\n"}, "r", branch="dfe/hunt/x/1")

    porcelain.push(str(writer.path), str(remote), b":refs/heads/dfe/hunt/x/1")

    assert writer.review_branch_files("config/hunts") == []


def test_only_reads_the_branches_it_picks(tmp_path):
    repo = _local(tmp_path)
    for name in ("x", "y"):
        repo.publish({f"config/hunts/{name}.yaml": "a: 2\n"}, "r", branch=f"dfe/hunt/{name}/1")

    files = repo.review_branch_files("config/hunts", only=lambda branch: branch == "dfe/hunt/y/1")

    assert [f.name for f in files] == ["y.yaml"]


def test_names_that_are_not_utf8_are_read(tmp_path):
    repo = _local(tmp_path)
    file, hunts, config, root, commit = (
        Blob.from_string(b"c: 1\n"),
        Tree(),
        Tree(),
        Tree(),
        Commit(),
    )
    hunts.add(b"caf\xe9.yaml", 0o100644, file.id)
    config.add(b"hunts", 0o40000, hunts.id)
    root.add(b"config", 0o40000, config.id)
    commit.tree = root.id
    commit.author = commit.committer = b"t <t@t>"
    commit.author_time = commit.commit_time = commit.author_timezone = commit.commit_timezone = 0
    commit.message = b"by hand"
    with Repo(str(repo.path)) as git:
        for made in (file, hunts, config, root, commit):
            git.object_store.add_object(made)
        git.refs[Ref(b"refs/heads/dfe/hunt/caf\xe9/1")] = commit.id

    [change] = repo.review_branch_files("config/hunts")

    assert (change.branch, change.name) == ("dfe/hunt/caf\ufffd/1", "caf\ufffd.yaml")


def test_a_listing_leaves_out_a_branch_this_clone_has_not_fetched(tmp_path):
    remote, branch = seeded_remote(tmp_path)
    here = _pushing(tmp_path, "here", remote, branch)
    here.publish({"config/hunts/m.yaml": "m: 1\n"}, "main")
    there = _pushing(tmp_path, "there", remote, branch)
    here.publish({"config/hunts/a.yaml": "a: 1\n"}, "r", branch="dfe/hunt/x/1")
    there.publish({"config/hunts/b.yaml": "b: 1\n"}, "r", branch="dfe/hunt/y/1")

    def listed() -> list[str]:
        heads = here.listed_branch_heads()
        files = here.review_branch_files("config/hunts", heads=heads, deletions=True)
        return [file.branch for file in files]

    assert listed() == ["dfe/hunt/x/1"]
    here.branch_heads()
    assert listed() == ["dfe/hunt/x/1", "dfe/hunt/y/1"]
    for gone, left in (("x", "y"), ("y", None)):
        porcelain.branch_delete(str(remote), f"dfe/hunt/{gone}/1")
        assert listed() == ([f"dfe/hunt/{left}/1"] if left else [])
