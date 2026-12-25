#  Project:      dfe-engine
#  File:         tests/support/merge_commits.py
#  Purpose:      Turn a deploy repo's newest commit into a merge
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Turn a deploy repo's newest commit into a merge of the commits a test names."""

from collections.abc import Sequence
from pathlib import Path

from dulwich.objects import Commit, ObjectID
from dulwich.refs import HEADREF
from dulwich.repo import Repo


def make_head_a_merge(repo_path: Path, parents: Sequence[str]) -> None:
    """Give the newest commit at *repo_path* the *parents*, main's own first in a forge's merge."""
    with Repo(str(repo_path)) as repo:
        merge = repo[repo.head()]
        assert isinstance(merge, Commit)
        merge.parents = [ObjectID(parent.encode()) for parent in parents]
        repo.object_store.add_object(merge)
        repo.refs[repo.refs.follow(HEADREF)[0][-1]] = merge.id
