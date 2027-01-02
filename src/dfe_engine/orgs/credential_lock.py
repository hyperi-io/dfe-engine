#  Project:      dfe-engine
#  File:         orgs/credential_lock.py
#  Purpose:      One engine at a time writes the ingest credentials and bearer secrets
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The lock every ingest credential write and bearer secret sync takes.

It is an ``flock`` on a file beside the org records, so every engine sharing those
records takes the same one. The kernel releases it when its holder dies.
"""

import fcntl
import os
import threading
import time
from pathlib import Path

from scalo.secrets import SecretsError

from dfe_engine.file_lock import still_named

DEFAULT_TIMEOUT_SECONDS = 30
"""How long a write waits for another engine's. ``orgs.credential_lock_timeout_seconds`` defaults to it."""

_POLL_SECONDS = 0.02


class CredentialLockError(SecretsError):
    """The lock was not taken, so the write it guards did not start."""

    guards = "the ingest credentials"


class CredentialLock:
    """Held by one thread of one engine at a time. The holding thread may take it again."""

    def __init__(
        self,
        path: Path,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        guards: str = CredentialLockError.guards,
    ) -> None:
        """Lock on *path*, which is made on the first use and never removed.

        Args:
            path: The lock file, on the filesystem that holds the records.
            timeout_seconds: How long one enter waits, for this engine's threads and every
                other engine together.
            guards: What the lock guards, named in a timeout.
        """
        self._path = path
        self._timeout = timeout_seconds
        self._guards = guards
        self._thread = threading.RLock()
        self._depth = 0
        self._fd = -1

    def __enter__(self) -> None:
        """Take the lock.

        Raises:
            CredentialLockError: Another holder kept it past the timeout, or the file
                cannot be locked.
        """
        try:
            self._enter()
        except CredentialLockError as exc:
            exc.guards = self._guards
            raise

    def _enter(self) -> None:
        deadline = time.monotonic() + self._timeout
        if not self._thread.acquire(timeout=self._timeout):
            raise CredentialLockError(f"the credential lock was not free in {self._timeout:g}s")
        try:
            if self._depth == 0:
                self._fd = self._take(deadline)
            self._depth += 1
        except BaseException:
            self._thread.release()
            raise

    def __exit__(self, *_exc: object) -> None:
        """Release what the matching enter took."""
        try:
            self._depth -= 1
            if self._depth == 0:
                os.close(self._fd)  # closing the only descriptor drops the flock
        finally:
            self._thread.release()

    def _take(self, deadline: float) -> int:
        """The descriptor of the lock file the path names, locked by *deadline*."""
        while True:
            fd = self._take_open(deadline)
            named = False
            try:
                named = still_named(fd, self._path)
            except OSError as exc:
                raise CredentialLockError(f"credential lock file not checked: {exc}") from exc
            finally:
                if not named:  # removed or replaced while this waited
                    os.close(fd)
            if named:
                return fd
            if time.monotonic() >= deadline:
                raise CredentialLockError(
                    f"the credential lock file kept being replaced for {self._timeout:g}s"
                )

    def _take_open(self, deadline: float) -> int:
        """The descriptor of the lock file as opened, locked."""
        try:
            fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise CredentialLockError(f"credential lock file not opened: {exc}") from exc
        try:
            while not _locked(fd):
                if time.monotonic() >= deadline:
                    raise CredentialLockError(
                        f"another engine held the credential lock for {self._timeout:g}s"
                    )
                time.sleep(_POLL_SECONDS)
        except BaseException as exc:
            os.close(fd)
            if isinstance(exc, OSError):
                raise CredentialLockError(f"credential lock not taken: {exc}") from exc
            raise
        return fd


def _locked(fd: int) -> bool:
    """Whether this call locked *fd*, False while another holder has it."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True
