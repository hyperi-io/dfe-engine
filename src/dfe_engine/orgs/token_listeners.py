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
disabled or its listeners are edited. With gitops on the list is a direct commit to the
deploy repo's ``governance/settings/ingest_listeners.yaml``, else that path under the
config directory.
"""

from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from ruamel.yaml import YAMLError
from scalo.logger import logger

from dfe_engine.orgs.ingest_credentials import BEARER_LISTENERS, IngestListener
from dfe_engine.yaml_utils import yaml_dump, yaml_load

if TYPE_CHECKING:
    from dfe_engine.gitcrud.engine import GitCrud

CLASS = "gov_settings"
NAME = "ingest_listeners"
KEY = "token_required"
# With gitops off the doc keeps the deploy repo's path, under the config directory.
PLAIN_FILE = Path("governance") / "settings" / f"{NAME}.yaml"

# The author of a write no operator asked for by name: a credential's own write.
ENGINE_ACTOR = "dfe-engine"

# A commit from anyone else moves the head a conditional write was read at.
_WRITE_ATTEMPTS = 5


class UnreadableListenersError(ValueError):
    """The stored doc holds something other than a list of listeners."""


class TokenListenerStore:
    """The listeners that need a token, in the deploy repo or the config directory."""

    def __init__(self, *, config_dir: Path, crud: GitCrud | None) -> None:
        self._crud = crud
        self._path = config_dir / PLAIN_FILE

    def get(self) -> frozenset[IngestListener]:
        """The stored listeners, none while nothing is stored.

        Raises:
            UnreadableListenersError: The doc holds something other than a list of listeners.
        """
        return _listeners(self._doc())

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
        """
        added = self._write(actor=actor, add=frozenset(listeners), remove=frozenset())
        if added:
            logger.info("ingest listeners now need a token", listeners=sorted(added))
        return added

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

    def _doc(self) -> object:
        """The stored doc, an empty mapping when there is none."""
        # Imported here: gitcrud loads settings, which loads the orgs package.
        from dfe_engine.gitcrud.engine import ResourceNotFoundError

        try:
            if self._crud is not None:
                return self._crud.get(cls_name=CLASS, name=NAME)
            if not (self._path.is_file()):
                return {}
            return yaml_load(source=self._path) or {}
        except ResourceNotFoundError:
            return {}
        except YAMLError as exc:
            raise UnreadableListenersError(f"The ingest-listeners doc is not YAML: {exc}") from exc

    def _write(
        self,
        *,
        actor: str,
        add: frozenset[IngestListener],
        remove: frozenset[IngestListener],
    ) -> frozenset[IngestListener]:
        """Apply *add* and *remove* to the stored list, returning the listeners that changed."""
        if self._crud is None:
            held = self.get()
            wanted = (held | add) - remove
            if wanted != held:
                self._path.parent.mkdir(exist_ok=True, parents=True)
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
            return held ^ wanted


def _listeners(doc: object) -> frozenset[IngestListener]:
    """The listeners *doc* names.

    Raises:
        UnreadableListenersError: *doc* is not a mapping whose list names only bearer listeners.
    """
    if not (isinstance(doc, dict)):
        raise UnreadableListenersError(f"The ingest-listeners doc is {doc!r}, not a mapping")
    stored = doc.get(KEY, [])
    if not (isinstance(stored, list)) or any(name not in BEARER_LISTENERS for name in stored):
        raise UnreadableListenersError(
            f"The ingest-listeners doc's {KEY} is {stored!r}, not listener names"
        )
    return frozenset(listener for listener in BEARER_LISTENERS if listener in stored)
