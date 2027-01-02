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
down is finished later, and nothing takes the name before then. A mark that can't be
read holds the name its file has, and nothing else it noted. Any other entry in that folder
is skipped with one warning.
"""

import fcntl
import os
import stat
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TextIO

from scalo.logger import logger

from dfe_engine.file_lock import still_named
from dfe_engine.names import VALID_NAME

type ClearSaved = Callable[[str, str], None]
"""Clears every saved object of one ``(scope, scope_id)``, raising where it can't."""


class MarkNotStoredError(OSError):
    """The disk refused a delete's mark, so nothing was deleted."""


class SavedObjectsLeftError(RuntimeError):
    """What a delete or a dropped id left is still stored, so nothing may take it."""

    def __init__(
        self, what: str, *, advice: str = "Send the request again once ClickHouse answers."
    ) -> None:
        super().__init__(f"Saved objects left by {what} are still stored")
        self.advice = advice


def _unreadable(name: str) -> SavedObjectsLeftError:
    return SavedObjectsLeftError(
        f"'{name}', whose delete mark can't be read,",
        advice=(
            "Fix the file the server log names, then send the request again. Remove it instead "
            "only once the data database's repository table holds nothing saved under the name "
            "or its ids."
        ),
    )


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


def _lines(text: str) -> list[str]:
    # A tenant id may hold other line-break characters, so only a newline ends a line.
    return [line for line in text.split("\n") if line]


class DeleteMarks:
    """The marks kept beside one store's records.

    A mark is locked while its delete is under way or being finished, across every process
    sharing the directory.
    """

    def __init__(self, records_dir: Path) -> None:
        self._dir = Path(records_dir) / ".deleting"
        # The entries already logged.
        self._logged: set[str] = set()

    def names(self) -> list[str]:
        """Every name marked whose mark can be read.

        Raises:
            SavedObjectsLeftError: The folder can't be read.
        """
        return [name for name in self._entries() if self._read(name)[1] is not None]

    def _entries(self) -> list[str]:
        """Everything in the folder, marks or not.

        Raises:
            SavedObjectsLeftError: The folder can't be read, so any name may be marked.
        """
        try:
            entries = sorted(os.listdir(self._dir))
        except FileNotFoundError, NotADirectoryError:
            entries = []
        except OSError as exc:
            if self._first(""):
                logger.error(
                    "the delete marks can't be read, so no new name is taken",
                    path=str(self._dir),
                    error=type(exc).__name__,
                )
            raise SavedObjectsLeftError(
                "deletes whose marks can't be read",
                advice="Fix the folder the server log names, then send the request again.",
            ) from exc
        self._logged.discard("")
        return entries

    def require_readable(self) -> None:
        """Raise ``SavedObjectsLeftError`` while any mark can't be read, its lines being unknown."""
        for name in self._entries():
            marked, lines = self._read(name)
            if marked and lines is None:
                raise _unreadable(name)

    def _read(self, name: str) -> tuple[bool, list[str] | None]:
        """Whether *name* is marked, and its lines, None where they can't be read. No lock."""
        path = self._dir / name
        if not VALID_NAME.match(name):  # a filesystem's own file, such as .nfs*
            if self._first(name):
                logger.warning("not a delete's mark, so skipped", path=str(path))
            return False, None
        try:
            if stat.S_ISREG(path.stat().st_mode):
                lines = _lines(path.read_text(encoding="utf-8"))
                self._logged.discard(name)
                return True, lines
        except FileNotFoundError:
            if not path.is_symlink():
                self._logged.discard(name)
                return False, None  # gone since it was listed
        except OSError, UnicodeDecodeError:
            pass
        self._report(name)
        return True, None

    def _report(self, name: str) -> None:
        if self._first(name):
            logger.error(
                "a delete mark can't be read or written, so its name is held until the file is fixed. "
                "Removing it leaves what the repository table holds under the name and its ids",
                path=str(self._dir / name),
            )

    def _first(self, name: str) -> bool:
        """Whether *name* has not been logged yet."""
        first = name not in self._logged
        self._logged.add(name)
        return first

    def holds(self, name: str) -> bool:
        """Whether *name* is marked."""
        path = self._dir / name
        return path.exists() or path.is_symlink()

    def claimed(self, markers: set[str]) -> list[str]:
        """Each marked name that is one of *markers*, or notes one.

        Read without the lock, so a write never waits on the clearing of an unrelated name.
        A mark's lines are stored before its record changes, and are only ever added to.

        Raises:
            SavedObjectsLeftError: The folder can't be read.
        """
        found = []
        for name in self._entries():
            marked, lines = self._read(name)
            if marked and not markers.isdisjoint([name, *(lines or [])]):
                found.append(name)
        return found

    @contextmanager
    def marking(self, name: str, lines: Iterable[str] = ()) -> Generator[list[str]]:
        """Mark *name*, noting *lines*, and hold the mark for the block.

        Yields what an unfinished mark of *name* had noted already, which is kept.

        Raises:
            MarkNotStoredError: The disk refused the mark.
            SavedObjectsLeftError: The mark already there can't be read.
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
            f = open(self._dir / name, "a+", encoding="utf-8")
            try:
                fcntl.flock(f, fcntl.LOCK_EX)
                # Removed while this waited for the lock, so make another.
                if still_named(f.fileno(), self._dir / name):
                    f.seek(0)
                    try:
                        text = f.read()
                    except UnicodeDecodeError:
                        # Held, since what it noted can't be told.
                        self._report(name)
                        raise _unreadable(name) from None
                    kept = _lines(text)
                    if text and not text.endswith("\n"):
                        f.write("\n")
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
        """The lines of *name*'s mark, held for the block, or None where it is not marked.

        Raises:
            SavedObjectsLeftError: The mark can't be read.
        """
        if not VALID_NAME.match(name):
            yield None
            return
        path = self._dir / name
        while True:
            try:
                f = open(path, "r+", encoding="utf-8")
            except FileNotFoundError:
                if not path.is_symlink():
                    yield None
                    return
                self._report(name)
                raise _unreadable(name) from None
            except OSError:
                self._report(name)
                raise _unreadable(name) from None
            with f:
                fcntl.flock(f, fcntl.LOCK_EX)
                if not still_named(f.fileno(), path):
                    continue
                lines = None
                if stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    with suppress(UnicodeDecodeError):
                        lines = _lines(f.read())
                if lines is None:
                    self._report(name)
                    raise _unreadable(name)
                yield lines
                return

    def forget(self, name: str) -> None:
        """Drop *name*'s mark, read or not, under which nothing is left."""
        try:
            with self.held(name) as lines:
                if lines is not None:
                    self.remove(name)
        except SavedObjectsLeftError:
            with suppress(IsADirectoryError):
                self.remove(name)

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
