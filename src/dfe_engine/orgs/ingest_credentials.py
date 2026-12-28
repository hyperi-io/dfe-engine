#  Project:      dfe-engine
#  File:         orgs/ingest_credentials.py
#  Purpose:      Ingest credentials an org owns, and the orgs each one's records may land in
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Ingest credentials: the bearer tokens senders present to dfe-receiver.

Each credential is owned by one org and binds the orgs its records may land in.
dfe-receiver reads the binding as ``ingest_bindings.credentials.<id>`` and holds a
record's ``_org_id`` to it, so a record lands only in an org its credential is
bound to. The id is the receiver's key for the binding and the ``<id>:`` before
each token in its bearer secret, which is why ids are unique across every org.

One with a ``wec`` block has no token and none of these listeners: it signs Windows
hosts in (:mod:`dfe_engine.orgs.wec`), and binds the org that owns it alone.

Records are YAML files, ``{dir}/{id}.yaml``, with the id as the filename stem. The
token itself is never stored here: it lives in the secrets backend
(:mod:`dfe_engine.orgs.ingest_tokens`).
"""

import builtins
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator
from scalo.logger import logger

from dfe_engine.orgs.wec import WecIdentity
from dfe_engine.yaml_utils import yaml_load, yaml_staged

# dfe-receiver's is_credential_id: a ':' would split a token entry.
CREDENTIAL_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"

# The engine's own credential, which its synthetic-data streams present. It never turns a listener's auth on.
SYNTHETIC_DATA_CREDENTIAL = "dfe-engine-synthetic-data"

IngestListener = Literal["http", "grpc", "otlp", "splunk_hec", "prometheus_rw"]
"""A dfe-receiver listener that authenticates a bearer token, by its transport label."""

BEARER_LISTENERS: tuple[IngestListener, ...] = get_args(IngestListener)

LISTENER_SECTIONS: dict[IngestListener, str] = {
    "http": "server",
    "grpc": "grpc",
    "otlp": "otlp",
    "splunk_hec": "splunk_hec",
    "prometheus_rw": "prometheus_rw",
}
"""The dfe-receiver config section whose ``auth`` block authenticates each listener."""


class IngestCredential(BaseModel):
    """One ingest credential, as it is stored.

    Attributes:
        name: The credential id, unique across every org.
        org: The org that owns it. It is always one of ``orgs``.
        orgs: The orgs its records may land in, by org name.
        default_org: The org its records take when no rule picks one of ``orgs``.
        listeners: The receiver listeners that accept its token.
        created_at: ISO 8601 time of the first mint.
        rotated_at: ISO 8601 time of the last mint.
        token_id: Which stored token is its current one. Every mint stores its token
            under a new one, so no two writes ever share a token's secret.
        wec: The Windows hosts it signs in, in place of a token.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str = Field(pattern=CREDENTIAL_ID_PATTERN)
    org: str
    orgs: list[str] = Field(min_length=1)
    default_org: str
    listeners: list[IngestListener] = Field(default_factory=list)
    created_at: str = ""
    rotated_at: str = ""
    token_id: str = ""
    wec: WecIdentity | None = None

    @model_validator(mode="after")
    def _has_listeners_or_wec(self) -> IngestCredential:
        if (self.wec is None) != bool(self.listeners):
            raise ValueError("a credential has listeners or a wec block, never both")
        if self.wec is not None and self.orgs != [self.org]:
            raise ValueError("a credential with a wec block binds the org that owns it alone")
        return self

    def content(self) -> dict[str, object]:
        """The fields an operator sets, which the credential's ETag is taken over."""
        return self.model_dump(
            mode="json", exclude={"created_at", "rotated_at", "token_id"}, exclude_none=True
        )


class CredentialIdTakenError(ValueError):
    """Another org already holds a credential with this id."""


class RecordNotChangedError(RuntimeError):
    """The disk refused a record change after its tokens were taken off the receiver."""


class CredentialChangedError(ValueError):
    """The stored credential is not the one a conditional write was made against."""


class RevokedCredentialChangedError(CredentialChangedError):
    """Another write changed the credential after a delete took its token off, so it is kept."""


class CredentialGoneError(KeyError):
    """Another write removed the credential while a delete was taking its token off."""


_ID_TAKEN = (
    "Ingest credential id '{name}' is taken; ids are unique across every org because the "
    "receiver keys its bindings on them"
)


def _checked_condition(*, new: bool, current: IngestCredential | None) -> None:
    """Raises: ValueError: A write was conditioned on both being new and on a stored credential."""
    if new and current is not None:
        raise ValueError("a credential write is conditioned on new or on current, never both")


class IngestCredentialRegistry:
    """YAML-backed store for ingest credentials, one ``{id}.yaml`` per credential.

    Built by :class:`~dfe_engine.orgs.registry.OrgRegistry`, whose change listeners
    it calls after every write, so a listener sees credential and org writes alike.
    ``removed`` is called with each deleted credential as it was stored, after ``changed``.
    ``listing`` is called with a credential before it is stored and the listeners the
    write adds to it, and returns those it newly closed. ``unlisting`` is called with a stored credential and the
    listeners a write is about to take it off, and raises to refuse the write. ``revoking``
    is called with a credential about to be stored with fewer listeners, before it is, and
    raises to refuse the write. ``lock`` is held from the last look at the stored record
    until it is replaced or removed, and every engine on this directory takes the same one.
    """

    def __init__(
        self,
        directory: Path,
        changed: Callable[[str], None],
        removed: Callable[[IngestCredential], None],
        listing: Callable[[IngestCredential, frozenset[IngestListener]], frozenset[IngestListener]],
        unlisting: Callable[[IngestCredential, frozenset[IngestListener]], None],
        revoking: Callable[[IngestCredential], None],
        lock: AbstractContextManager[object],
    ) -> None:
        self._lock = lock
        self._dir = directory
        self._dir.mkdir(parents=True, exist_ok=True)
        self._changed = changed
        self._removed = removed
        self._listing = listing
        self._unlisting = unlisting
        self._revoking = revoking

    def get(self, name: str) -> IngestCredential | None:
        """The credential named *name*, or None when there is none."""
        if re.fullmatch(CREDENTIAL_ID_PATTERN, name) is None:
            return None
        path = self._dir / f"{name}.yaml"
        if not path.exists():
            return None
        return self._read(path)

    def list(self) -> builtins.list[IngestCredential]:
        """Every credential, sorted by id."""
        return [self._read(p) for p in sorted(self._dir.glob("*.yaml"))]

    def readable(self) -> builtins.list[IngestCredential]:
        """Every credential whose file loads, sorted by id."""
        found = []
        for path in sorted(self._dir.glob("*.yaml")):
            try:
                found.append(self._read(path))
            except Exception as exc:  # a parse, a shape or a read failure all leave it unloadable
                logger.warning(
                    "Skipped an ingest credential file that does not load",
                    path=str(path),
                    error=str(exc),
                )
        return found

    def owned_by(self, org: str) -> builtins.list[IngestCredential]:
        """The credentials *org* owns, sorted by id."""
        return [c for c in self.list() if c.org == org]

    def binding(self, org: str) -> builtins.list[IngestCredential]:
        """The credentials another org owns that bind *org*, sorted by id."""
        return [c for c in self.list() if c.org != org and org in c.orgs]

    def put(
        self,
        credential: IngestCredential,
        *,
        new: bool = False,
        current: IngestCredential | None = None,
        admit: Callable[[], None] | None = None,
    ) -> frozenset[IngestListener]:
        """Create or replace *credential*, closing the listeners it adds first.

        Args:
            credential: The credential to store.
            new: Store it only where no credential has its id.
            current: Store it only where the stored credential is still this one.
            admit: Called once no other credential write or org delete can land before
                this one. What it raises refuses the write.

        Returns:
            The listeners that needed no token until this write.

        Raises:
            CredentialIdTakenError: Another org owns a credential with this id.
            CredentialChangedError: ``new`` and one is stored, the stored one is not
                ``current``, or it moved while the list was being written.
            ListenersNotStoredError: It takes the credential off a listener the list
                could not be shown to hold. Nothing is written.
            SecretsError: Its token could not be taken off a listener it drops, or another
                engine's write did not end in time. Nothing is written.
            RecordNotChangedError: The disk refused the record once the token was off.
        """
        _checked_condition(new=new, current=current)
        held = self.get(credential.name)
        if held is not None and held.org != credential.org:
            raise CredentialIdTakenError(_ID_TAKEN.format(name=credential.name))
        if (new and held is not None) or (current is not None and held != current):
            raise CredentialChangedError(f"Ingest credential '{credential.name}' changed")
        dropped = frozenset(held.listeners if held else ()) - frozenset(credential.listeners)
        if held is not None:
            self._unlisting(held, dropped)
        record = credential.model_dump(mode="json", exclude={"name"}, exclude_none=True)
        added = frozenset(credential.listeners) - frozenset(held.listeners if held else ())
        # Written out first, so a disk that refuses the record closes nothing. It takes its
        # place after the list is stored, so a crash between the two leaves listeners closed.
        with yaml_staged(record, self._path(credential)) as place:
            closed = self._listing(credential, added)
            with self._lock:
                self._require_unmoved(credential.name, held)
                if admit is not None:
                    admit()
                if dropped:
                    self._revoking(credential)
                    # A writer that takes no lock, such as an editor, may have changed it.
                    try:
                        self._require_unmoved(credential.name, held)
                    except CredentialChangedError:
                        # The revoke narrowed the other write's listeners too.
                        self._changed(credential.org)
                        raise
                try:
                    place()
                except OSError as exc:
                    if not dropped:
                        raise
                    raise RecordNotChangedError(
                        f"Ingest credential '{credential.name}' not stored"
                    ) from exc
        self._changed(credential.org)
        return closed

    def delete(
        self,
        name: str,
        *,
        current: IngestCredential | None = None,
        hold: bool = True,
        revoke: Callable[[], None] | None = None,
        notify: bool = True,
    ) -> None:
        """Remove the credential named *name*.

        Args:
            name: The credential id.
            current: Remove it only where the stored credential is still this one.
            hold: Close its listeners first. False where the caller has, or where its
                token was never handed out.
            revoke: Called once the listeners are closed, before the record goes. What
                it raises leaves the record in place.
            notify: Tell the org listeners. False where the caller tells them once.

        Raises:
            KeyError: No credential has that id.
            CredentialChangedError: The stored credential is not ``current``, or it
                moved while the list was being written.
            ListenersNotStoredError: The list could not be shown to hold its listeners.
                Nothing is removed.
            RevokedCredentialChangedError: It moved while ``revoke`` ran, and is kept.
            CredentialGoneError: Another write removed it while this one was deleting it.
            RecordNotChangedError: The disk kept the record.
            SecretsError: Another engine's write did not end in time. Nothing is removed.
        """
        held = self.get(name)
        if held is None:
            raise KeyError(name)
        if current is not None and held != current:
            raise CredentialChangedError(f"Ingest credential '{name}' changed")
        if hold:
            self._unlisting(held, frozenset(held.listeners))
        with self._lock:
            self._require_unmoved(name, held)
            if revoke is not None:
                revoke()
                # A writer that takes no lock, such as an editor, may have changed it.
                now = self.get(name)
                if now is None:
                    raise CredentialGoneError(name)
                if now != held:
                    raise RevokedCredentialChangedError(f"Ingest credential '{name}' changed")
            try:
                self._path(held).unlink()
            except FileNotFoundError as exc:
                raise CredentialGoneError(name) from exc
            except OSError as exc:
                raise RecordNotChangedError(f"Ingest credential '{name}' not removed") from exc
        if notify:
            self._changed(held.org)
        self._removed(held)

    def _require_unmoved(self, name: str, held: IngestCredential | None) -> None:
        """Refuse a write another one beat while this waited on the closed list or the lock.

        Raises:
            CredentialChangedError: The stored credential is no longer *held*.
        """
        if self.get(name) != held:
            raise CredentialChangedError(f"Ingest credential '{name}' changed")

    def _path(self, credential: IngestCredential) -> Path:
        return self._dir / f"{credential.name}.yaml"

    def _read(self, path: Path) -> IngestCredential:
        data: dict = yaml_load(path)
        data["name"] = path.stem
        return IngestCredential.model_validate(data)
