#  Project:      dfe-engine
#  File:         auth/password_reviews.py
#  Purpose:      Which password change is still waiting on a review in the deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Which password change is still waiting on a review in the deploy repo."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from scalo.logger import logger

from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.yaml_utils import YAMLError, yaml_load_string

if TYPE_CHECKING:
    from dfe_engine.auth.accounts import Account, AccountStore
    from dfe_engine.gitcrud.engine import GitCrud


@dataclass(frozen=True, slots=True)
class PasswordFile:
    """Where the deploy repo keeps one account's password."""

    rbac_class: str
    name: str
    section: str = ""
    """The key the password's fields sit under, empty for the top of the file."""

    def fields(self, doc: object) -> dict:
        """The part of *doc* that has the password's fields, empty when it isn't there."""
        if self.section and isinstance(doc, dict):
            doc = doc.get(self.section)
        return doc if isinstance(doc, dict) else {}

    def hash_in(self, content: str) -> str:
        """The password hash in the file's *content*, empty when it has none or doesn't parse."""
        try:
            value = self.fields(yaml_load_string(content)).get("password_hash")
        except YAMLError:
            return ""
        return value if isinstance(value, str) else ""


def review_branches(
    gc: GitCrud, file: PasswordFile, password_hash: str, *, fetch: bool
) -> dict[str, str | None]:
    """The review branches not merged into main that carry *password_hash*, each with its merge base.

    A branch is found by the file it changes, not by its name.

    Raises:
        GitopsRemoteError: The deploy repo could not be read.
    """
    cls = gc.resource_class(file.rbac_class)
    changes = gc.repo.review_branch_files(
        cls.directory,
        bound="read",
        fetch=fetch,
        holds=lambda name, content: (
            name == f"{file.name}{cls.suffix}" and file.hash_in(content()) == password_hash
        ),
    )
    return {change.branch: change.base for change in changes}


def waiting_branch(gc: GitCrud, file: PasswordFile, password_hash: str) -> str:
    """The open review that would put *password_hash* on main, empty when there is none.

    A squash merge leaves its branch behind, so a branch whose hash main has had since it
    was cut isn't open. Neither is one since which main went back to an earlier hash.

    Raises:
        GitopsRemoteError: The deploy repo could not be read.
    """
    branches = review_branches(gc, file, password_hash, fetch=True)
    if branches:
        gc.repo.refresh()
    for branch, base in branches.items():
        if not _settled_on_main(gc, file, password_hash, base):
            return branch
    return ""


def _settled_on_main(gc: GitCrud, file: PasswordFile, password_hash: str, base: str | None) -> bool:
    """Whether main has had *password_hash*, or gone back to an earlier one, since *base*."""
    cls = gc.resource_class(file.rbac_class)
    path = f"{cls.directory}/{file.name}{cls.suffix}"
    current: str | None = None
    current_is_new, moved = True, False
    for content, after in gc.repo.tracked_history(path, since=base):
        held = file.hash_in(content)
        if held == password_hash or (moved and held == current):
            return True
        if moved:
            continue
        if current is None or held == current:
            current, current_is_new = held, after
        elif current_is_new:
            moved = True
        else:
            return False
    return False


def keeps_live_password(
    gc: GitCrud, file: PasswordFile, live: Account, account_store: AccountStore
) -> bool:
    """Whether *live* keeps its password at start, though main has another hash for it.

    It does while a review of it is open. It also does while the deploy repo can't be
    read, and is then listed in ``account_store.unsettled`` until it can.
    """
    try:
        branch = waiting_branch(gc, file, live.password_hash)
    except GitopsRemoteError as exc:
        account_store.unsettled[live.username] = live.password_hash
        logger.warning(
            "Kept an account's live password: the deploy repo's reviews can't be read",
            account=live.username,
            error=str(exc),
        )
        return True
    if branch:
        logger.info(
            "Kept an account's live password while its review is open",
            account=live.username,
            branch=branch,
        )
        return True
    logger.info(
        "Took an account's password from the deploy repo: no review of the live one is open",
        account=live.username,
    )
    return False
