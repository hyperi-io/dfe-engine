#  Project:      dfe-engine
#  File:         delete_marks.py
#  Purpose:      Marks of deletes whose saved objects may still be stored
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Marks of deletes whose saved objects may still be stored.

A mark is a file in ``.deleting`` beside the records of an org, group or account, named
after it. It goes once what the delete left has gone, so a delete made while ClickHouse is
down is finished later, and nothing takes the name before then. Anything else in that
folder is skipped with one warning.
"""

import fcntl
import os
import stat
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

from scalo.logger import logger

from dfe_engine.names import VALID_NAME

type ClearSaved = Callable[[str, str], None]
"""Clears every saved object of one ``(scope, scope_id)``, raising where it can't."""


class MarkNotStoredError(OSError):
    """The disk refused a delete's mark, so nothing was deleted."""


class SavedObjectsLeftError(RuntimeError):
    """What a delete or a dropped id left is still stored, so nothing may take it."""

    def __init__(self, what: str) -> None:
        super().__init__(f"Saved objects left by {what} are still stored")


def clear_saved_scopes(
    *, clear: ClearSaved | None, scopes: Iterable[tuple[str, str]], what: str
) -> None:
    """Clear each of *scopes*, left by *what*.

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
        # The entries already warned of.
        self._skipped: set[str] = set()

    def names(self) -> list[str]:
        """Every name marked."""
        return [name for name in self._entries() if self._lines(name) is not None]

    def _entries(self) -> list[str]:
        """Everything in the folder, marks or not."""
        try:
            return sorted(os.listdir(self._dir))
        except FileNotFoundError, NotADirectoryError:
            return []

    def _lines(self, name: str) -> list[str] | None:
        """The lines of *name*'s mark, read without the lock, or None where there is no mark."""
        path = self._dir / name
        try:
            # A mark is a file named after a record, never a folder or a filesystem's own.
            if VALID_NAME.match(name) and stat.S_ISREG(path.stat().st_mode):
                return path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            if not path.is_symlink():
                return None  # gone since it was listed
        except OSError, UnicodeDecodeError:
            pass
        self._skip(name)
        return None

    def _skip(self, name: str) -> None:
        if name not in self._skipped:
            self._skipped.add(name)
            logger.warning("not a delete's mark, so skipped", path=str(self._dir / name))

    def holds(self, name: str) -> bool:
        """Whether *name* is marked."""
        return (self._dir / name).exists()

    def claimed(self, markers: set[str]) -> list[str]:
        """Each marked name that is one of *markers*, or notes one.

        Read without the lock, so a write never waits on the clearing of an unrelated name.
        A mark's lines are stored before its record changes, and are only ever added to.
        """
        found = []
        for name in self._entries():
            lines = self._lines(name)
            if lines is not None and not markers.isdisjoint([name, *lines]):
                found.append(name)
        return found

    @contextmanager
    def marking(self, name: str, lines: Iterable[str] = ()) -> Generator[list[str]]:
        """Mark *name*, noting *lines*, and hold the mark for the block.

        Yields what an unfinished mark of *name* had noted already, which is kept.

        Raises:
            MarkNotStoredError: The disk refused the mark.
        """
        try:
            f, kept = self._write(name, lines)
        except OSError as exc:
            raise MarkNotStoredError(f"The delete of '{name}' could not be marked") from exc
        with f:  # closing releases the lock
            yield kept

    def _write(self, name: str, lines: Iterable[str]) -> tuple[TextIO, list[str]]:
        """*name*'s mark with *lines* added, open and locked, and what it noted before."""
        try:
            self._dir.mkdir()
        except FileExistsError:
            pass
        else:
            _sync_folder(self._dir.parent)
        while True:
            f = open(self._dir / name, "a+", encoding="utf-8", errors="replace", newline="\n")
            try:
                fcntl.flock(f, fcntl.LOCK_EX)
                # Removed while this waited for the lock, so make another.
                if os.fstat(f.fileno()).st_nlink:
                    f.seek(0)
                    kept = f.read().splitlines()
                    f.writelines(f"{line}\n" for line in lines if line not in kept)
                    f.flush()
                    # On disk before the record goes, or a crash could keep one change only.
                    os.fsync(f.fileno())
                    _sync_folder(self._dir)
                    return f, kept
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
            except OSError:
                self._skip(name)
                yield None
                return
            with f:
                fcntl.flock(f, fcntl.LOCK_EX)
                if os.fstat(f.fileno()).st_nlink:
                    try:
                        lines = f.read().splitlines()
                    except UnicodeDecodeError:
                        self._skip(name)
                        lines = None
                    yield lines
                    return

    def remove(self, name: str) -> None:
        """Forget *name*'s mark."""
        (self._dir / name).unlink(missing_ok=True)


def _sync_folder(folder: Path) -> None:
    """Put *folder*'s entries on disk."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
