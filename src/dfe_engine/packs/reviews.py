#  Project:      dfe-engine
#  File:         packs/reviews.py
#  Purpose:      Find the review that holds a change of each pack
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A pack change held for review is a branch that changes the pack's install record.

Git records no close, so a review closed without merging counts until its branch is deleted.
"""

from dataclasses import dataclass
from typing import Literal

from dfe_engine.gitcrud.engine import GitCrud
from dfe_engine.gitcrud.routing import branch_resource
from dfe_engine.gitops.branch_history import BranchHeads
from dfe_engine.packs.record import RECORD_CLASS

type ChangeName = Literal["install", "update", "remove"]


@dataclass(frozen=True, slots=True)
class OpenReview:
    """A review branch not yet merged, and what merging it does to its pack."""

    branch: str
    change: ChangeName


def open_reviews(crud: GitCrud, heads: BranchHeads) -> dict[str, OpenReview]:
    """Return the newest open review of each pack that has one, by pack name."""
    rc = crud.resource_class(RECORD_CLASS)
    rbac_class = rc.rbac_prefix or rc.name

    def of_a_pack(branch: str) -> bool:
        # A name that isn't UTF-8 comes back altered, so its head can't be looked up.
        known = f"refs/heads/{branch}".encode() in heads.refs
        return known and branch_resource(branch, rbac_class, RECORD_CLASS) is not None

    files = crud.repo.review_branch_files(
        rc.directory,
        heads=heads,
        only=of_a_pack,
        # A callback here skips each merged branch before its merge base is looked for.
        unmerged=lambda _branch: None,
        deletions=True,
    )
    found: dict[str, OpenReview] = {}
    with crud.repo.history(heads) as history:
        for file in sorted(files, key=lambda f: (f.committed_at, f.branch), reverse=True):
            name = file.name.removesuffix(rc.suffix)
            if name == file.name or name in found or history.has_taken(rc.directory, [file]):
                continue
            change: ChangeName = "update"
            if file.removed:
                change = "remove"
            elif file.base_content is None:
                change = "install"
            found[name] = OpenReview(file.branch, change)
    return found
