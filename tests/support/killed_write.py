#  Project:      dfe-engine
#  File:         tests/support/killed_write.py
#  Purpose:      A process that writes the deploy repo and is killed part way
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Run as ``python -m tests.support.killed_write REMOTE CLONE BRANCH POINT``.

The process takes SIGKILL at POINT, so nothing of it runs after: ``staged`` before the
commit, ``locked`` while it holds the index lock, ``committed`` before the push and
``review`` before a review's commit is off the tracked branch. No REMOTE is ``-``.
"""

import os
import signal
import sys
from typing import Any, NoReturn

from dulwich.file import GitFile

from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.gitops.repo import GitopsRepo


def _die(*_args: Any, **_kwargs: Any) -> NoReturn:
    os.kill(os.getpid(), signal.SIGKILL)
    raise AssertionError("the process outlived SIGKILL")


def main(remote: str, clone: str, branch: str, point: str) -> None:
    url = "" if remote == "-" else remote
    repo = GitopsRepo(local_path=clone, repo_url=url, branch=branch, push=bool(url))
    repo.ensure()

    def locked(message: str) -> NoReturn:
        with GitFile(os.path.join(clone, ".git", "index"), "wb"):
            _die()
        raise AssertionError("the process outlived SIGKILL")

    match point:
        case "staged":
            repo._commit = _die
        case "locked":
            repo._commit = locked
        case "committed":
            repo._push_tracked = _die
        case "review":
            repo._open_review = _die
    crud = GitCrud(repo, default_registry())
    review = "review/policies-killed" if point == "review" else ""
    crud.put_many([("policies", "killed", {"type": "x"})], "t", "cfg: killed", branch=review)


if __name__ == "__main__":
    main(*sys.argv[1:])
