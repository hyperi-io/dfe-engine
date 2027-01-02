#  Project:      dfe-engine
#  File:         packs/reviews.py
#  Purpose:      Find the review that holds a change of each pack
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A pack change held for review is on a branch named for the pack.

Git records no close, so a review closed without merging counts until its branch is deleted.
"""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from scalo.logger import logger

from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.routing import branch_resource
from dfe_engine.gitops.branch_history import BranchHeads, damaged_object_errors
from dfe_engine.packs.record import RECORD_CLASS

type ChangeName = Literal["install", "update", "remove"]


@dataclass(frozen=True, slots=True)
class OpenReview:
    """A review branch not yet merged, and what merging it does to its pack."""

    branch: str
    change: ChangeName


def open_reviews(
    crud: GitCrud, heads: BranchHeads, packs: Collection[str]
) -> dict[str, OpenReview]:
    """Return the newest open review opened for each of *packs* that has one, by pack name.

    A review whose objects can't be read is logged and left out.
    """
    rc = crud.resource_class(RECORD_CLASS)
    rbac_class = rc.rbac_prefix or rc.name

    def of_these(branch: str) -> bool:
        # A name that isn't UTF-8 comes back altered, so nobody could find the branch by it.
        known = f"refs/heads/{branch}".encode() in heads.refs
        return known and branch_resource(branch, rbac_class, RECORD_CLASS) in packs

    found: dict[str, OpenReview] = {}
    with crud.repo.history(heads) as history:
        for review in crud.repo.unmerged_branches(heads, of_these):
            pack = branch_resource(review.name, rbac_class, RECORD_CLASS)
            if pack is None or pack in found:
                continue
            try:
                record = f"{rc.directory}/{pack}{rc.suffix}"
                held = history.blob(review.head, record)
                before = None if review.base is None else history.blob(review.base, record)
                # An update can leave the record as it was, so its other files stand in for it.
                paths = [record] if held != before else history.changed(review.base, review.head)
                if not paths or history.has_taken(review.head, review.base, paths):
                    continue
                change: ChangeName = "update"
                if heads.tracked is None or history.blob(heads.tracked, record) is None:
                    change = "install"
                elif held is None:
                    change = "remove"
            except damaged_object_errors() as exc:
                logger.warning("pack review unreadable", branch=review.name, error=str(exc))
                continue
            found[pack] = OpenReview(review.name, change)
    return found
