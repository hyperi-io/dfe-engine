#  Project:      dfe-engine
#  File:         gitops/branch_history.py
#  Purpose:      The deploy repo's branches from one read, and the commits behind the tracked one
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The deploy repo's branches from one read, and the commits behind the tracked one."""

import stat
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class BranchHeads:
    """Every branch of the deploy repo as one read found it.

    Attributes:
        refs: Each ref and its commit id.
        tracked: The tracked branch's head, None when there is no such branch.
        commits: The tree and parents of each commit read so far.
        entries: The mode and object id of each name looked up in a tree so far.
    """

    refs: dict[bytes, bytes]
    tracked: bytes | None
    commits: dict[bytes, tuple[bytes, list[bytes]]] = field(default_factory=dict, compare=False)
    entries: dict[tuple[bytes, bytes], tuple[int, bytes] | None] = field(
        default_factory=dict, compare=False
    )


class TrackedHistory:
    """The commits behind the tracked branch, each read once for however many files."""

    def __init__(self, repo: Any, heads: BranchHeads) -> None:
        self._repo = repo
        self._heads = heads

    def parents(self, commit: bytes) -> list[bytes]:
        """The parents of *commit* this clone has, none at a shallow clone's edge."""
        return self._commit(commit)[1]

    def behind(self, commit: bytes, *, stop: bytes | None = None) -> Iterator[bytes]:
        """*commit* and all of its history by any parent, never going past *stop*."""
        seen, queue = {commit, stop}, [commit] if commit != stop else []
        while queue:
            current = queue.pop()
            yield current
            unseen = [parent for parent in self.parents(current) if parent not in seen]
            seen.update(unseen)
            queue += unseen

    def since(self, base: bytes | None) -> set[bytes]:
        """The tracked branch's commits, by any parent, that aren't in the history of *base*."""
        if self._heads.tracked is None:
            return set()
        found = set(self.behind(self._heads.tracked, stop=base))
        # Only a merged line that was cut before the base gets past it to a root.
        if base is not None and any(not self.parents(commit) for commit in found):
            found.difference_update(self.behind(base))
        return found

    def changed(self, base: bytes | None, head: bytes) -> list[str]:
        """The path of each file that differs between two commits, every file of *head* for no *base*."""
        from dulwich.diff_tree import tree_changes
        from dulwich.objects import ObjectID

        before = None if base is None else ObjectID(self._commit(base)[0])
        after = ObjectID(self._commit(head)[0])
        sides = (
            side
            for change in tree_changes(self._repo.object_store, before, after)
            for side in (change.old, change.new)
        )
        paths = {side.path for side in sides if side is not None and side.path}
        return sorted(path.decode("utf-8", "surrogateescape") for path in paths)

    def has_taken(self, head: bytes, base: bytes | None, paths: Sequence[str]) -> bool:
        """Whether main has held what one branch changes, as after a squash merge and a later edit.

        Args:
            head: The branch's head.
            base: Its merge base with main, None when they share no history.
            paths: The files it changes.
        """
        held = {path: self.blob(head, path) for path in paths}

        def took(commit: bytes, path: str, blob: bytes | None) -> bool:
            if self.blob(commit, path) != blob:
                return False
            # A line cut before the file was added lacks it too, having removed nothing.
            return blob is not None or any(
                self.blob(parent, path) is not None for parent in self.parents(commit)
            )

        return any(
            all(took(commit, path, blob) for path, blob in held.items())
            for commit in self.since(base)
        )

    def blob(self, commit: bytes, path: str) -> bytes | None:
        """The object id of the regular file at *path* in *commit*, or None."""
        entry: tuple[int, bytes] | None = (stat.S_IFDIR, self._commit(commit)[0])
        for name in path.encode("utf-8", "surrogateescape").split(b"/"):
            if entry is None or not stat.S_ISDIR(entry[0]):
                return None
            entry = self._entry(entry[1], name)
        return entry[1] if entry is not None and stat.S_ISREG(entry[0]) else None

    def text(self, blob: bytes | None) -> str:
        """The content of *blob*, empty for None."""
        return "" if blob is None else self._repo[blob].data.decode("utf-8", errors="replace")

    def nearest_that_load[T](self, path: str, load: Callable[[str], T | None]) -> list[T | None]:
        """What *load* makes of the file at *path* in the nearest commit where it answers, on each line of history back from the tracked head.

        A line that ends before such a commit adds None. Each version is loaded once.
        """
        if self._heads.tracked is None:
            return []
        seen, queue = {self._heads.tracked}, deque([self._heads.tracked])
        by_blob: dict[bytes | None, T | None] = {None: None}
        found: list[T | None] = []
        while queue:
            commit = queue.popleft()
            blob = self.blob(commit, path)
            if blob not in by_blob:
                by_blob[blob] = load(self.text(blob))
            loaded, parents = by_blob[blob], self.parents(commit)
            if loaded is not None or not parents:
                found.append(loaded)
                continue
            unseen = [parent for parent in parents if parent not in seen]
            seen.update(unseen)
            queue += unseen
        return found

    def _commit(self, commit: bytes) -> tuple[bytes, list[bytes]]:
        known = self._heads.commits.get(commit)
        if known is None:
            loaded = self._repo[commit]
            parents = [parent for parent in loaded.parents if parent in self._repo]
            known = self._heads.commits[commit] = (loaded.tree, parents)
        return known

    def _entry(self, tree_id: bytes, name: bytes) -> tuple[int, bytes] | None:
        key = tree_id, name
        if key not in self._heads.entries:
            tree = self._repo[tree_id]
            self._heads.entries[key] = tree[name] if name in tree else None
        return self._heads.entries[key]
