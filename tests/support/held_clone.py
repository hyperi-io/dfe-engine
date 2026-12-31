#  Project:      dfe-engine
#  File:         tests/support/held_clone.py
#  Purpose:      A deploy-repo clone held by a rollback that failed
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Leave a clone holding a failed write, and keep it from being put right."""

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import Any, NoReturn

import pytest
from dulwich import porcelain

from dfe_engine.gitops.repo import GitopsRepo


def _refused(*_args: Any, **_kwargs: Any) -> NoReturn:
    raise PermissionError("the volume refused it")


@contextmanager
def no_reset() -> Generator[None]:
    """Fail every hard reset in the block, so no clone is put right."""
    with pytest.MonkeyPatch.context() as broken:
        broken.setattr(porcelain, "reset", _refused)
        yield


def hold(repo: GitopsRepo, artifacts: Mapping[str, str]) -> None:
    """Fail the rollback of a review write of *artifacts*, which *repo* then holds."""
    with no_reset(), pytest.raises(PermissionError):
        repo.publish(artifacts, message="held", branch="review/held")
