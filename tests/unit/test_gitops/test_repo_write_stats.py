#  Project:      dfe-engine
#  File:         tests/unit/test_gitops/test_repo_write_stats.py
#  Purpose:      One write to the deploy repo looks at no file it does not write
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A write holds the deploy repo's locks, so its work can't grow with the tree."""

import os
from pathlib import Path

import pytest

from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.settings import GitopsPackSettings

_FILES = 100


@pytest.fixture
def repo(tmp_path: Path) -> GitopsRepo:
    # Packing lists the object directories on its own schedule, so it is off here.
    repo = GitopsRepo(
        local_path=str(tmp_path / "deploy"),
        branch="main",
        pack=GitopsPackSettings(loose_objects=0),
    )
    repo.ensure()
    repo.publish({f"rules/r{i}.yaml": f"n: {i}\n" for i in range(_FILES)}, "cfg: rules")
    return repo


def test_one_write_stats_no_file_it_does_not_write(
    repo: GitopsRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    lstat = os.lstat

    def noted(path, *args, **kwargs):
        seen.append(os.fsdecode(path))
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", noted)

    assert repo.publish({"choices/one.yaml": "off: true\n"}, "cfg: one choice").changed

    assert not [path for path in seen if "/rules/" in path]
