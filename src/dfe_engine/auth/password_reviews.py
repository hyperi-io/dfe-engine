#  Project:      dfe-engine
#  File:         auth/password_reviews.py
#  Purpose:      Which password change is still waiting on a review in the deploy repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Which password change is still waiting on a review in the deploy repo."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.auth.accounts import Account
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.yaml_utils import yaml_load_string

if TYPE_CHECKING:
    from pathlib import Path

    from dfe_engine.auth.accounts import AccountStore
    from dfe_engine.gitcrud.engine import GitCrud
    from dfe_engine.gitops.branch_history import BranchHeads, TrackedHistory

PASSWORD_STATE = ("password_hash", "password_change_required", "seeded_password_hash")
"""The fields one copy of an account takes from another along with its password."""


@dataclass(frozen=True, slots=True)
class PasswordFile:
    """Where the deploy repo keeps one account's password.

    Attributes:
        rbac_class: The gitcrud class of the file.
        name: The file's name in that class.
        section: The key the password's fields sit under, empty for the top of the file.
    """

    rbac_class: str
    name: str
    section: str = ""

    def path(self, gc: GitCrud) -> str:
        """The file's path in the deploy repo."""
        cls = gc.resource_class(self.rbac_class)
        return f"{cls.directory}/{self.name}{cls.suffix}"

    @staticmethod
    def _document(content: str) -> dict[str, Any]:
        """The file's *content* as a mapping, where an empty file is an empty one."""
        doc = yaml_load_string(content)
        if doc is None:
            return {}
        if not isinstance(doc, dict):
            raise ValueError("The file is not a YAML mapping")
        return doc

    def password(self, content: str) -> dict[str, Any]:
        """The password's fields in the file's *content*, with an empty hash when it has none.

        Raises:
            Exception: The content doesn't load, which the YAML reader has no one type for, or
                the file or the password's section isn't a mapping.
        """
        doc = self._document(content)
        if self.section:
            doc = doc.get(self.section)
            doc = {} if doc is None else doc
        if not isinstance(doc, dict):
            raise ValueError("The password's section is not a mapping")
        held = {field: doc[field] for field in PASSWORD_STATE if field in doc}
        account = Account.model_validate({"username": self.name, "password_hash": "", **held})
        return account.model_dump(include=set(PASSWORD_STATE))

    def on_main(self, content: str) -> dict[str, Any]:
        """The password's fields in main's copy of the file, which has to load whole.

        Raises:
            Exception: As :meth:`password`, or the content isn't UTF-8 or no account a start would take.
        """
        if "\N{REPLACEMENT CHARACTER}" in content:
            raise ValueError("The file is not valid UTF-8")
        if not self.section:
            Account.model_validate({**self._document(content), "username": self.name})
        return self.password(content)

    def value(self, content: str) -> str:
        """What a review of the file changes: the password hash, empty when it has none.

        Raises:
            Exception: As :meth:`password`.
        """
        return self.password(content)["password_hash"]


@lru_cache(maxsize=1024)
def note_unreadable(repo: Path, ref: str, path: str) -> None:
    """Log a deploy repo file that doesn't load, once for each ref it is on."""
    logger.warning(
        "Skipped a deploy repo file that does not load", repo=str(repo), ref=ref, file=path
    )


def hash_at(gc: GitCrud, file: PasswordFile, ref: str, content: str) -> str | None:
    """The *file*'s value in *content* (:meth:`PasswordFile.value`), or None and a log line when it doesn't load."""
    try:
        return file.value(content)
    except Exception:
        note_unreadable(gc.repo_path, ref, file.path(gc))
        return None


def review_branches(
    gc: GitCrud,
    file: PasswordFile,
    password_hash: str,
    *,
    fetch: bool = True,
    heads: BranchHeads | None = None,
) -> dict[str, str | None]:
    """The review branches not merged into main that carry *password_hash*, each with its merge base.

    Args:
        gc: The deploy repo.
        file: Where it keeps the password. A branch is found by this file, not by its name.
        password_hash: The hash to look for.
        fetch: False looks at the branches this clone has and never reaches the forge.
        heads: The read of the deploy repo to look in, instead of a new one.

    Raises:
        GitopsRemoteError: The deploy repo could not be read.
    """
    held = _branches_with(gc, file, password_hash.__eq__, fetch=fetch, heads=heads)
    return {branch: base for branch, (_, base) in held.items()}


def _branches_with(
    gc: GitCrud,
    file: PasswordFile,
    wanted: Callable[[str], bool],
    *,
    fetch: bool = True,
    heads: BranchHeads | None = None,
) -> dict[str, tuple[str, str | None]]:
    """The unmerged review branches with a value of *file* that *wanted* picks, each with it and its merge base."""
    cls = gc.resource_class(file.rbac_class)
    values: dict[str, str] = {}

    def carries(branch: str, name: str, read: Callable[[], str]) -> bool:
        if name != f"{file.name}{cls.suffix}":
            return False
        value = hash_at(gc, file, branch, read())
        if value is None or not wanted(value):
            return False
        values[branch] = value
        return True

    changes = gc.repo.review_branch_files(
        cls.directory, bound="read", fetch=fetch, heads=heads, holds=carries
    )
    # The file holds other settings too, so a branch that leaves the password as it was isn't a review of it.
    return {
        change.branch: (values[change.branch], change.base)
        for change in changes
        if values[change.branch] != hash_at(gc, file, change.base or "", change.base_content or "")
    }


def waiting_branch(
    gc: GitCrud, file: PasswordFile, password_hash: str, heads: BranchHeads | None = None
) -> str:
    """The open review that would put *password_hash* on main, empty when there is none.

    Raises:
        GitopsRemoteError: The deploy repo could not be read.
    """
    return next(iter(open_reviews(gc, file, password_hash.__eq__, heads)), "")


def open_reviews(
    gc: GitCrud,
    file: PasswordFile,
    wanted: Callable[[str], bool],
    heads: BranchHeads | None = None,
) -> dict[str, str]:
    """The open reviews that would put a value of *file* that *wanted* picks on main, by branch.

    A squash merge leaves its branch behind, so a branch whose value main has had since it
    was cut isn't open. Neither is one since which main went back to an earlier value.

    Raises:
        GitopsRemoteError: The deploy repo could not be read.
    """
    if heads is None:
        heads = gc.repo.branch_heads(bound="read")
    held = _branches_with(gc, file, wanted, heads=heads)
    if not held:
        return {}
    with gc.repo.history(heads) as history:
        on_main = _HashesOnMain(gc, file, history)
        return {
            branch: value
            for branch, (value, base) in held.items()
            if not on_main.settled(value, None if base is None else base.encode())
        }


class _HashesOnMain:
    """The password hash one file had at each of main's commits."""

    def __init__(self, gc: GitCrud, file: PasswordFile, history: TrackedHistory) -> None:
        self._gc = gc
        self._file = file
        self._path = file.path(gc)
        self._history = history
        self._by_blob: dict[bytes | None, str] = {}
        self._by_commit: dict[bytes, str] = {}

    def at(self, commit: bytes) -> str:
        """The hash at *commit*, or its first parent's where the file has none or doesn't load."""
        skipped = []
        while commit not in self._by_commit:
            skipped.append(commit)
            value = self._load(commit)
            parents = self._history.parents(commit)
            if value or not parents:
                self._by_commit[commit] = value
            else:
                commit = parents[0]
        value = self._by_commit[commit]
        self._by_commit.update(dict.fromkeys(skipped, value))
        return value

    def _load(self, commit: bytes) -> str:
        blob = self._history.blob(commit, self._path)
        if blob not in self._by_blob:
            content = self._history.text(blob)
            self._by_blob[blob] = hash_at(self._gc, self._file, commit.decode(), content) or ""
        return self._by_blob[blob]

    def settled(self, password_hash: str, base: bytes | None) -> bool:
        """Whether main has had *password_hash*, or gone back to an earlier one, since *base*.

        A merge whose file doesn't load and the commit that fixes it count as one merge.
        """
        since = {
            commit: value for commit in self._history.since(base) if (value := self._load(commit))
        }
        # A merge can bring in a line cut before the base, whose older hash main didn't go back to.
        left = {value for commit, value in since.items() if self._changes(commit)}
        if password_hash in left:
            return True
        if base is not None:
            left.add(self.at(base))
        for commit, value in since.items():
            for parent in self._parents(commit):
                before = self.at(parent)
                if value == before or before not in left or not self._had(value, parent):
                    continue
                if value != self.at(self._mains_parent(commit, base)):
                    return True
        return False

    def _parents(self, commit: bytes) -> list[bytes]:
        """The nearest commits behind *commit* that have a hash, the first parent's line first."""
        seen: set[bytes] = set()
        found, stack = [], self._history.parents(commit)[::-1]
        while stack:
            parent = stack.pop()
            if parent in seen:
                continue
            seen.add(parent)
            if self._load(parent):
                found.append(parent)
            else:
                stack += self._history.parents(parent)[::-1]
        return found

    def _mains_parent(self, commit: bytes, base: bytes | None) -> bytes:
        """The parent main was at before *commit*: the first with *base* in its history, else the first.

        A clone cut before the review and behind main has main as its second parent when it
        pulls. One cut after it has *base* in both, so its own parent counts as main's.
        """
        parents = self._parents(commit)
        if base is None or len(parents) == 1:
            return parents[0]
        return next((p for p in parents if base in self._history.behind(p)), parents[0])

    def _changes(self, commit: bytes) -> bool:
        """Whether *commit*'s hash isn't the one every parent has."""
        parents = self._parents(commit)
        return not parents or any(self.at(parent) != self.at(commit) for parent in parents)

    def _had(self, password_hash: str, tip: bytes) -> bool:
        """Whether *tip* or its history has *password_hash*. Ancestry tells, so the order read in doesn't matter."""
        return any(self.at(commit) == password_hash for commit in self._history.behind(tip))


def password_on_main(
    gc: GitCrud, file: PasswordFile, live_hash: str, heads: BranchHeads
) -> dict[str, Any] | None:
    """The password's fields an account takes from main, or None when the live one stays.

    It stays while main has the same one or none, and while a review of it is open.

    Raises:
        GitopsRemoteError: The deploy repo could not be read.
        Exception: Main's copy of the file doesn't load.
    """
    if heads.tracked is None:
        return None
    with gc.repo.history(heads) as history:
        blob = history.blob(heads.tracked, file.path(gc))
        if blob is None:
            return None
        on_main = file.on_main(history.text(blob))
    if on_main["password_hash"] in ("", live_hash):
        return None
    branch = waiting_branch(gc, file, live_hash, heads)
    if branch:
        logger.info("Kept a live password while its review is open", file=file.name, branch=branch)
        return None
    return on_main


def password_at_start(
    gc: GitCrud,
    file: PasswordFile,
    live: Account,
    account_store: AccountStore,
    read_heads: Callable[[], BranchHeads],
) -> dict[str, Any] | None:
    """What :func:`password_on_main` gives *live* at start, or None while that can't be told.

    The account is then listed in ``account_store.unsettled``. No error stops the start.
    """
    try:
        on_main = password_on_main(gc, file, live.password_hash, read_heads())
    except Exception as exc:
        account_store.unsettled[live.username] = live.password_hash
        logger.warning(
            "Kept an account's live password: the deploy repo's copy can't be read",
            account=live.username,
            # Only the forge's own error is free of the file's content.
            error=str(exc) if isinstance(exc, GitopsRemoteError) else type(exc).__name__,
        )
        return None
    if on_main is not None:
        logger.info(
            "Took an account's password from the deploy repo: no review of the live one is open",
            account=live.username,
        )
    return on_main
