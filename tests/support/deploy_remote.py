#  Project:      dfe-engine
#  File:         tests/support/deploy_remote.py
#  Purpose:      A bare deploy repo with one commit, for gitops clones to fetch and push
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A bare remote a test owns, standing in for the forge that hosts the deploy repo."""

from pathlib import Path
from tempfile import TemporaryDirectory

from dulwich import porcelain
from dulwich.objects import Commit
from dulwich.refs import Ref
from dulwich.repo import Repo


def seeded_remote(tmp_path: Path) -> tuple[Path, str]:
    """Create a bare repo under ``tmp_path`` with one commit. Returns it and its branch."""
    remote = tmp_path / "remote.git"
    porcelain.init(str(remote), bare=True)
    seed = tmp_path / "seed"
    porcelain.clone(str(remote), str(seed))
    (seed / "README").write_text("seed\n", encoding="utf-8")
    porcelain.add(str(seed), paths=[str(seed / "README")])
    porcelain.commit(str(seed), message=b"init", author=b"t <t@t>", committer=b"t <t@t>")
    branch = porcelain.active_branch(str(seed)).decode()
    porcelain.push(str(seed), str(remote), f"refs/heads/{branch}".encode())
    return remote, branch


def remote_files(remote: Path, prefixes: tuple[str, ...], branch: str = "") -> set[str]:
    """Every file whose path starts with one of *prefixes*, on *branch* or the default one."""
    return set(remote_blobs(remote, prefixes, branch))


def remote_blobs(remote: Path, prefixes: tuple[str, ...], branch: str = "") -> dict[str, str]:
    """The git hash of what each of :func:`remote_files` holds, by path."""
    with Repo(str(remote)) as repo:
        head = repo[repo.refs[Ref(f"refs/heads/{branch}".encode())] if branch else repo.head()]
        assert isinstance(head, Commit)
        entries = list(repo.object_store.iter_tree_contents(head.tree))
    held = {entry.path.decode(): entry.sha.decode() for entry in entries}
    return {path: sha for path, sha in held.items() if path.startswith(prefixes)}


def write_meanwhile(monkeypatch, crud, method: str, change, *, times: int = 1) -> None:
    """Run *change* just before each of the next *times* calls of the *crud* write *method*."""
    write, left = getattr(crud, method), [change] * times

    def write_after(*args, **kwargs):
        if left:
            with monkeypatch.context() as plain:
                plain.setattr(crud, method, write)
                left.pop()()
        return write(*args, **kwargs)

    monkeypatch.setattr(crud, method, write_after)


def edit_branch(remote: Path, branch: str, path: str, text: str) -> None:
    """Commit *text* at *path* on *branch* of the remote, as a person would."""
    who = b"t <t@t>"
    with TemporaryDirectory() as scratch:
        porcelain.clone(str(remote), scratch, branch=branch.encode()).close()
        file = Path(scratch) / path
        file.write_text(text, encoding="utf-8")
        porcelain.add(scratch, paths=[str(file)])
        porcelain.commit(scratch, message=b"by hand", author=who, committer=who)
        porcelain.push(scratch, str(remote), f"refs/heads/{branch}".encode())


def merge_branch(remote: Path, branch: str) -> None:
    """Merge *branch* into the remote's default branch, with that branch as the first parent.

    A branch merged before changes nothing, as on a forge.
    """
    who = b"forge <f@f>"
    with TemporaryDirectory() as scratch:
        porcelain.clone(str(remote), scratch).close()
        with Repo(scratch) as repo:
            theirs = repo.refs[Ref(f"refs/remotes/origin/{branch}".encode())]
        merged, conflicts = porcelain.merge(
            scratch, theirs, no_ff=True, message=b"Merge", author=who, committer=who
        )
        assert not conflicts
        if merged is None:
            return
        head = porcelain.active_branch(scratch)
        porcelain.push(scratch, str(remote), b"refs/heads/" + head)
    with Repo(str(remote)) as repo:
        assert repo.head() == merged
