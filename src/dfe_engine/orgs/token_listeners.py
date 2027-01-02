#  Project:      dfe-engine
#  File:         orgs/token_listeners.py
#  Purpose:      The receiver listeners that need a bearer token until an operator opens them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Which receiver listeners need a bearer token, kept after their last credential goes.

A listener is stored here before the first ingest credential that lists it is, and only
an operator removes it, so it stays closed when that credential is deleted, its org is
disabled or its listeners are edited. A write that takes a credential off a listener is
refused unless the list holds it. With gitops on the list is a direct commit to the
deploy repo's ``governance/settings/ingest_listeners.yaml``, else that path under the
config directory.
"""

import errno
import fcntl
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from scalo.logger import logger

from dfe_engine.orgs.ingest_credentials import BEARER_LISTENERS, IngestListener
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, yaml_dump, yaml_load

if TYPE_CHECKING:
    from dfe_engine.gitcrud.engine import GitCrud
    from dfe_engine.settings import GitopsSettings

CLASS = "gov_settings"
NAME = "ingest_listeners"
KEY = "token_required"
# With gitops off the doc keeps the deploy repo's path, under the config directory.
PLAIN_FILE = Path("governance") / "settings" / f"{NAME}.yaml"

# The author of a write no operator asked for by name: a credential's own write.
ENGINE_ACTOR = "dfe-engine"

# A commit from anyone else moves the head a conditional write was read at.
_WRITE_ATTEMPTS = 5

# A link loop, or a file where a directory belongs, which no retry clears.
_LASTING_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR})

_NOT_YAML = "it cannot be loaded as YAML"
_NOT_A_LIST = f"its {KEY} is not a list of listener names"


class UnreadableListenersError(ValueError):
    """The stored doc cannot be opened or loaded, or does not list listeners.

    Attributes:
        fault: What is wrong with the doc, in words that hold none of its text.
    """

    def __init__(self, message: str, *, fault: str = "it cannot be read") -> None:
        super().__init__(message)
        self.fault = fault


class ListenersNotStoredError(RuntimeError):
    """The list does not hold the listeners a write is about to take a credential off."""


class ListNotReadError(ListenersNotStoredError):
    """The doc could not be read this time, for a reason that may pass."""


class ListWriteRefusedError(RuntimeError):
    """The write of the list failed for a reason a retry does not clear."""


class TokenListenerStore:
    """The listeners that need a token, in the deploy repo or the config directory."""

    def __init__(
        self, *, config_dir: Path, crud: GitCrud | None, gitops: GitopsSettings | None = None
    ) -> None:
        self._crud = crud
        self._path = config_dir / PLAIN_FILE
        self._pushes = gitops is None or gitops.push

    def get(self) -> frozenset[IngestListener]:
        """The stored listeners, none while nothing is stored.

        Raises:
            UnreadableListenersError: The doc holds something other than a list of listeners.
            GitopsUnavailableError: The deploy repo is not cloned yet.
        """
        doc = self._doc()
        return frozenset() if doc is None else _listeners(doc)

    def require(
        self, listeners: Iterable[IngestListener], *, actor: str = ENGINE_ACTOR
    ) -> frozenset[IngestListener]:
        """Store that *listeners* need a token.

        Args:
            listeners: The listeners to close.
            actor: Who the commit is recorded against.

        Returns:
            The listeners this call added.

        Raises:
            UnreadableListenersError: The stored doc cannot be read, so it is not rewritten.
            ConcurrencyConflictError: The deploy repo kept moving under the write.
            GitopsUnavailableError: The deploy repo is unreachable.
            ListWriteRefusedError: The write failed and a retry would fail too.
        """
        added = self._write(actor=actor, add=frozenset(listeners), remove=frozenset())
        if added:
            logger.info("ingest listeners now need a token", listeners=sorted(added))
        return added

    def hold(self, listeners: Iterable[IngestListener]) -> None:
        """Close *listeners* and confirm it, before a write takes a credential off them.

        Raises:
            ListenersNotStoredError: The list does not hold them, so the caller changes nothing.
        """
        from dfe_engine.gitcrud.engine import ConcurrencyConflictError
        from dfe_engine.gitops.repo import GitopsRemoteError

        wanted = frozenset(listeners)
        if not wanted:
            return
        try:
            self.require(wanted)
            self._confirm(wanted)
        except (
            *STORED_YAML_ERRORS,
            ConcurrencyConflictError,
            GitopsRemoteError,
            ListWriteRefusedError,
            OSError,
        ) as exc:
            raise ListenersNotStoredError(str(exc)) from exc

    def _confirm(self, wanted: frozenset[IngestListener]) -> None:
        """Ask the remote deploy repo for *wanted*.

        This clone can hold a list the remote has since changed, which reads as stored
        while the remote cannot be reached.

        Raises:
            ListenersNotStoredError: The remote does not hold them.
        """
        crud = self._crud
        if crud is None or not self._pushes or not crud.repo.has_remote:
            return
        try:
            doc = crud.get_remote(CLASS, NAME)
        except STORED_YAML_ERRORS as exc:
            raise UnreadableListenersError(
                f"The remote's doc cannot be loaded: {type(exc).__name__}", fault=_NOT_YAML
            ) from exc
        if not doc or not wanted <= _listeners(doc):
            raise ListenersNotStoredError("the remote deploy repo does not hold them")

    def release(
        self, listeners: Iterable[IngestListener], *, actor: str
    ) -> frozenset[IngestListener]:
        """Drop *listeners* from the list, so each needs a token only while a credential lists it.

        Args:
            listeners: The listeners to open.
            actor: Who the commit is recorded against.

        Returns:
            The listeners this call removed.

        Raises:
            UnreadableListenersError: The stored doc cannot be read, so it is not rewritten.
            ConcurrencyConflictError: The deploy repo kept moving under the write.
        """
        return self._write(actor=actor, add=frozenset(), remove=frozenset(listeners))

    def _doc(self) -> object | None:
        """The stored doc, None only when nothing is at its path."""
        path = self._path if self._crud is None else self._crud.repo.path / PLAIN_FILE
        try:
            if self._crud is not None:
                return self._crud.get(cls_name=CLASS, name=NAME)
            return yaml_load(source=path) or {}
        except (FileNotFoundError, IsADirectoryError) as exc:
            # A directory or a link out of the repo in its place is a list nobody can read.
            if _nothing_at(path):
                return None
            raise UnreadableListenersError(
                "The ingest-listeners doc is not a file", fault="it is not a file"
            ) from exc
        except (OSError, *STORED_YAML_ERRORS) as exc:
            # The deploy repo's reader raises a ValueError over the disk's own error.
            failed = exc if isinstance(exc, OSError) else exc.__cause__
            if not isinstance(failed, OSError):
                # The class alone: a parse error's text can quote the file.
                raise UnreadableListenersError(
                    f"The ingest-listeners doc cannot be loaded: {type(exc).__name__}",
                    fault=_NOT_YAML,
                ) from exc
            # Not str(failed), which names the path and reaches the caller.
            if isinstance(failed, PermissionError) or failed.errno in _LASTING_ERRNOS:
                raise UnreadableListenersError(
                    f"The ingest-listeners doc cannot be opened: {failed.strerror}",
                    fault=f"it cannot be opened ({failed.strerror})",
                ) from exc
            raise ListNotReadError(
                f"The ingest-listeners doc was not read: {failed.strerror}"
            ) from exc

    def _write(
        self,
        *,
        actor: str,
        add: frozenset[IngestListener],
        remove: frozenset[IngestListener],
    ) -> frozenset[IngestListener]:
        """Apply *add* and *remove* to the stored list, returning the listeners that changed."""
        if self._crud is None:
            self._path.parent.mkdir(exist_ok=True, parents=True)
            # Held from the read to the write, so concurrent changes add up.
            with self._path.with_name(f".{self._path.name}.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                held = self.get()
                wanted = (held | add) - remove
                if wanted != held:
                    yaml_dump(data={KEY: sorted(wanted)}, dest=self._path)
            return held ^ wanted
        return self._commit(crud=self._crud, actor=actor, add=add, remove=remove)

    def _commit(
        self,
        *,
        crud: GitCrud,
        actor: str,
        add: frozenset[IngestListener],
        remove: frozenset[IngestListener],
    ) -> frozenset[IngestListener]:
        """As :meth:`_write`, conditional on the head read, so no replica's write is lost."""
        from dfe_engine.gitcrud.commit_policy import CommitContext, build_message
        from dfe_engine.gitcrud.engine import ConcurrencyConflictError
        from dfe_engine.gitops.repo import GitopsRemoteError

        summary = "require a token" if add else "open a listener"
        message = build_message(
            CommitContext(actor=actor, ctype="cfg", scope=NAME, summary=summary)
        )
        attempt = 1
        while True:
            with crud.reading():
                revision = crud.head_revision()
                held = self.get()
            wanted = (held | add) - remove
            if wanted == held:
                return frozenset()
            try:
                crud.put(
                    actor=actor,
                    base_revision=revision,
                    cls_name=CLASS,
                    doc={KEY: sorted(wanted)},
                    message=message,
                    name=NAME,
                )
            except ConcurrencyConflictError:
                if attempt >= _WRITE_ATTEMPTS:
                    raise
                attempt += 1
                continue
            except GitopsRemoteError as exc:
                if exc.transient:
                    raise
                raise ListWriteRefusedError(str(exc)) from exc
            return held ^ wanted


def _nothing_at(path: Path) -> bool:
    """Whether *path* is empty, which a link loop or a file among its parents is not."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _listeners(doc: object) -> frozenset[IngestListener]:
    """The listeners *doc* names.

    Raises:
        UnreadableListenersError: *doc* is not a mapping whose list names only bearer listeners.
    """
    if not (isinstance(doc, dict)):
        raise UnreadableListenersError(
            "The ingest-listeners doc is not a mapping", fault=_NOT_A_LIST
        )
    stored = doc.get(KEY)
    if not (isinstance(stored, list)) or any(name not in BEARER_LISTENERS for name in stored):
        raise UnreadableListenersError(
            f"The ingest-listeners doc's {KEY} is not a list of listener names",
            fault=_NOT_A_LIST,
        )
    return frozenset(listener for listener in BEARER_LISTENERS if listener in stored)
