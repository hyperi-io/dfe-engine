#  Project:      dfe-engine
#  File:         delete_marks.py
#  Purpose:      Marks of deleted orgs and groups whose saved objects may still be stored
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Marks of deleted orgs and groups whose saved objects may still be stored.

A mark is a file in ``.deleting`` beside the records, named after what was deleted. It
goes once what the delete left has gone, so a delete made while ClickHouse is down is
finished later, and nothing takes the name before then.
"""

import fcntl
import os
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

type ClearSaved = Callable[[str, str], None]
"""Clears every saved object of one ``(scope, scope_id)``, raising where it can't."""


class MarkNotStoredError(OSError):
    """The disk refused a delete's mark, so nothing was deleted."""


class SavedObjectsLeftError(RuntimeError):
    """A deleted name's saved objects are still stored, so nothing may take the name."""

    def __init__(self, what: str) -> None:
        super().__init__(f"Saved objects of the deleted {what} are still stored")


def clear_saved_scopes(
    *, clear: ClearSaved | None, scopes: Iterable[tuple[str, str]], what: str
) -> None:
    """Clear each of *scopes*, left by the deleted *what*.

    Raises:
        SavedObjectsLeftError: One could not be cleared, or nothing here can reach them.
    """
    if clear is None:
        raise SavedObjectsLeftError(what)
    try:
        for scope, scope_id in scopes:
            clear(scope, scope_id)
    except Exception as exc:  # whatever stops it, something may still be stored
        raise SavedObjectsLeftError(what) from exc


class DeleteMarks:
    """The marks kept beside one store's records.

    A mark is locked while its delete is under way or being finished, across every process
    sharing the directory.
    """

    def __init__(self, records_dir: Path) -> None:
        self._dir = Path(records_dir) / ".deleting"

    def names(self) -> list[str]:
        """Every name marked."""
        try:
            return sorted(path.name for path in self._dir.iterdir())
        except FileNotFoundError:
            return []

    def holds(self, name: str) -> bool:
        """Whether *name* is marked."""
        return (self._dir / name).exists()

    @contextmanager
    def marking(self, name: str, lines: Iterable[str] = ()) -> Generator[None]:
        """Mark *name*, noting *lines*, and hold the mark for the block.

        Raises:
            MarkNotStoredError: The disk refused the mark.
        """
        try:
            f = self._write(name, lines)
        except OSError as exc:
            raise MarkNotStoredError(f"The delete of '{name}' could not be marked") from exc
        with f:  # closing releases the lock
            yield

    def _write(self, name: str, lines: Iterable[str]) -> TextIO:
        """*name*'s mark holding *lines*, open and locked."""
        self._dir.mkdir(exist_ok=True)
        while True:
            f = open(self._dir / name, "a", encoding="utf-8", newline="\n")
            try:
                fcntl.flock(f, fcntl.LOCK_EX)
                # Removed while this waited for the lock, so make another.
                if os.fstat(f.fileno()).st_nlink:
                    f.truncate(0)
                    f.writelines(f"{line}\n" for line in lines)
                    f.flush()
                    return f
            except BaseException:
                f.close()
                raise
            f.close()

    @contextmanager
    def held(self, name: str) -> Generator[list[str] | None]:
        """The lines of *name*'s mark, held for the block, or None where it is not marked."""
        while True:
            try:
                f = open(self._dir / name, "r+", encoding="utf-8")
            except FileNotFoundError:
                yield None
                return
            with f:
                fcntl.flock(f, fcntl.LOCK_EX)
                if os.fstat(f.fileno()).st_nlink:
                    yield f.read().splitlines()
                    return

    def remove(self, name: str) -> None:
        """Forget *name*'s mark."""
        (self._dir / name).unlink(missing_ok=True)
