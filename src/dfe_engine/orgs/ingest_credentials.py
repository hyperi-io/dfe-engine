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

One with a ``relay`` block is a remote site's: its records keep the org and source they
arrive with, and the block lists the pairs the site may write.

Records are YAML files, ``{dir}/{id}.yaml``, with the id as the filename stem. The
token itself is never stored here: it lives in the secrets backend
(:mod:`dfe_engine.orgs.ingest_tokens`).
"""

import builtins
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Annotated, Literal, get_args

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

# dfe-receiver takes a site's blocks on these alone and refuses its token on the rest.
RELAY_LISTENERS: tuple[IngestListener, ...] = ("http", "otlp")


def unread_files(names: Iterable[str]) -> str:
    """The credential files of *names*, as an answer names them."""
    return ", ".join(f"ingest-credentials/{name}.yaml" for name in sorted(names))


def _refuse_repeats(names: Iterable[str], what: str) -> None:
    """Raises: ValueError: *names* holds one of them twice."""
    if repeated := sorted(name for name, count in Counter(names).items() if count > 1):
        raise ValueError(f"{what} listed twice: {', '.join(repeated)}")


class RelayWrites(BaseModel):
    """One org a site writes to.

    Attributes:
        org: The org, by name.
        sources: The sources it may write there.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    org: str = Field(min_length=1)
    sources: list[Annotated[str, Field(min_length=1)]] = Field(
        min_length=1,
        description="The sources it may write there, each once for the org",
        json_schema_extra={"uniqueItems": True},
    )


class RelayScope(BaseModel):
    """What a remote site may write here.

    Attributes:
        writes: The orgs it writes to, each with the sources it may write there.
        forwards: The relay credentials of the sites whose records it passes on.
    """

    model_config = ConfigDict(
        extra="forbid",
        hide_input_in_errors=True,
        json_schema_extra={
            "anyOf": [
                {"required": [key], "properties": {key: {"minItems": 1}}}
                for key in ("writes", "forwards")
            ]
        },
    )

    writes: list[RelayWrites] = Field(default_factory=list)
    forwards: list[Annotated[str, Field(pattern=CREDENTIAL_ID_PATTERN)]] = Field(
        default_factory=list, json_schema_extra={"uniqueItems": True}
    )

    @model_validator(mode="after")
    def _names_each_once(self) -> RelayScope:
        if not self.writes and not self.forwards:
            raise ValueError("a relay needs an org to write to or a site to forward")
        pairs = [f"{entry.org}/{source}" for entry in self.writes for source in entry.sources]
        _refuse_repeats(pairs, "org and source")
        _refuse_repeats(self.forwards, "site")
        return self


class IngestCredential(BaseModel):
    """One ingest credential, as it is stored.

    Attributes:
        name: The credential id, unique across every org.
        org: The org that owns it. It is always one of ``orgs``, but for a relay.
        orgs: The orgs its records may land in, by org name. Empty for a relay.
        default_org: The org its records take when no rule picks one of ``orgs``. Empty
            for a relay.
        listeners: The receiver listeners that accept its token.
        created_at: ISO 8601 time of the first mint.
        rotated_at: ISO 8601 time of the last mint.
        token_id: Which stored token is its current one. Every mint stores its token
            under a new one, so no two writes ever share a token's secret.
        previous_token_id: The stored token a rotation replaced and left working, empty
            when there is none.
        wec: The Windows hosts it signs in, in place of a token.
        relay: What the remote site holding it may write, in place of ``orgs``.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str = Field(pattern=CREDENTIAL_ID_PATTERN)
    org: str
    orgs: list[str] = Field(default_factory=list)
    default_org: str = ""
    listeners: list[IngestListener] = Field(default_factory=list)
    created_at: str = ""
    rotated_at: str = ""
    token_id: str = ""
    previous_token_id: str = ""
    wec: WecIdentity | None = None
    relay: RelayScope | None = None

    @model_validator(mode="after")
    def _has_listeners_or_wec(self) -> IngestCredential:
        if (self.wec is None) != bool(self.listeners):
            raise ValueError("a credential has listeners or a wec block, never both")
        if self.wec is not None and self.orgs != [self.org]:
            raise ValueError("a credential with a wec block binds the org that owns it alone")
        return self

    @model_validator(mode="after")
    def _has_orgs_or_relay(self) -> IngestCredential:
        if self.relay is None:
            if not self.orgs or not self.default_org:
                raise ValueError("a credential has orgs and a default_org, or a relay block")
            return self
        if self.orgs or self.default_org or self.wec is not None:
            raise ValueError("a credential with a relay block has no orgs, default_org or wec")
        if other := [name for name in self.listeners if name not in RELAY_LISTENERS]:
            raise ValueError(f"a credential with a relay block takes no {other[0]} listener")
        return self

    def named_orgs(self) -> frozenset[str]:
        """Every org it names: its owner, those it binds and those its site writes to."""
        named = {self.org, *self.orgs}
        if self.default_org:
            named.add(self.default_org)
        if self.relay is not None:
            named.update(entry.org for entry in self.relay.writes)
        return frozenset(named)

    def content(self) -> dict[str, object]:
        """The fields an operator sets, which the credential's ETag is taken over."""
        return self.model_dump(
            mode="json",
            exclude={"created_at", "rotated_at", "token_id", "previous_token_id"},
            exclude_none=True,
        )

    def without_previous(self) -> IngestCredential:
        """This, with its newest token alone."""
        return self.model_copy(update={"previous_token_id": ""})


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


class RelayForwardError(ValueError):
    """A relay forwards to itself, to no site's credential, or round in a loop."""


class SiteForwardedError(ValueError):
    """Another site forwards to the site a delete names."""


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
    write adds to it, and returns those it newly closed. ``unlisting`` is called with a stored
    credential, the listeners a write is about to take it off and what an edit leaves in its
    place. It returns every listener something stops being accepted on, and raises to refuse
    the write. ``revoking`` is called with a credential whose edit stops one, before it is stored, and
    raises to refuse the write. ``reopening`` is called with the listeners a write closed
    and was then refused, and returns those still closed. ``lock`` is held from the last
    look at the stored record until it is replaced or removed, and every engine on this
    directory takes the same one.
    """

    def __init__(
        self,
        directory: Path,
        changed: Callable[[str], None],
        removed: Callable[[IngestCredential], None],
        listing: Callable[[IngestCredential, frozenset[IngestListener]], frozenset[IngestListener]],
        unlisting: Callable[..., frozenset[IngestListener]],
        revoking: Callable[[IngestCredential], None],
        reopening: Callable[[frozenset[IngestListener]], frozenset[IngestListener]],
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
        self._reopening = reopening
        self._broken: set[str] = set()

    def get(self, name: str) -> IngestCredential | None:
        """The credential named *name*, or None when there is none."""
        if re.fullmatch(CREDENTIAL_ID_PATTERN, name) is None:
            return None
        path = self._dir / f"{name}.yaml"
        if not path.exists():
            return None
        return self._read(path)

    def list(self) -> builtins.list[IngestCredential]:
        """Every credential whose file loads, sorted by id."""
        return self.scan()[0]

    def scan(self) -> tuple[builtins.list[IngestCredential], frozenset[str]]:
        """Every credential whose file loads, sorted by id, and the ids of those that do not.

        Raises:
            OSError: The directory cannot be listed.
        """
        found, broken = [], set()
        # Not glob, which reads a directory that can't be listed as an empty one.
        try:
            files = sorted(f for f in os.listdir(self._dir) if f.endswith(".yaml"))
        except FileNotFoundError:
            files = []
        for path in (self._dir / f for f in files):
            try:
                found.append(self._read(path))
            except Exception as exc:  # a parse, a shape or a read failure all leave it unloadable
                # Deleted since the listing, unless it is a link to nothing.
                if isinstance(exc, FileNotFoundError) and not path.is_symlink():
                    continue
                broken.add(path.stem)
                if path.stem not in self._broken:
                    logger.error(
                        "Skipped an ingest credential file that does not load",
                        path=str(path),
                        error=str(exc),
                    )
        self._broken = broken
        return found, frozenset(broken)

    def damaged(self) -> builtins.list[Path]:
        """The credential files that do not load."""
        return [self._dir / f"{name}.yaml" for name in sorted(self.scan()[1])]

    def owned_by(self, org: str) -> builtins.list[IngestCredential]:
        """The credentials *org* owns, sorted by id."""
        return [c for c in self.list() if c.org == org]

    def binding(self, org: str) -> builtins.list[IngestCredential]:
        """The credentials another org owns that bind *org* or write to it, sorted by id."""
        return [c for c in self.list() if c.org != org and org in c.named_orgs()]

    def refuse_forwarded(self, name: str) -> None:
        """Raises: SiteForwardedError: Naming each site or file that forwards to *name*, or may."""
        found, broken = self.scan()
        relays = [c for c in found if c.relay is not None and name in c.relay.forwards]
        if relays:
            raise SiteForwardedError(
                f"Site '{name}' is forwarded to by {', '.join(f"'{c.name}'" for c in relays)}: "
                "take it out of their forwards first"
            )
        if unread := [other for other in broken - {name} if self._may_forward(other, name)]:
            raise SiteForwardedError(
                f"Site '{name}' may be forwarded to by {unread_files(unread)}, which can't be "
                "read: fix or remove it first"
            )

    def _may_forward(self, credential: str, site: str) -> bool:
        """Whether the file of *credential*, which does not load, could forward to *site*."""
        try:
            doc = yaml_load(self._dir / f"{credential}.yaml")
            relay = doc.get("relay")
            if relay is None:
                # Cut short or misspelt unless it shows what an ordinary credential holds.
                return not (doc.get("orgs") or doc.get("wec"))
            forwards = relay.get("forwards")
            return forwards is None or site in forwards
        except Exception:  # a file with no such shape to look through leaves it open
            return True

    def check_forwards(self, credential: IngestCredential) -> None:
        """Check that each site *credential* forwards to is one, and that none leads back to it.

        Raises:
            RelayForwardError: Naming the site at fault.
        """
        if credential.relay is None:
            return
        found, broken = self.scan()
        forwards = {c.name: c.relay.forwards for c in found if c.relay is not None}
        held = self.get(credential.name)
        kept = held.relay.forwards if held is not None and held.relay is not None else []
        for first in credential.relay.forwards:
            if first == credential.name:
                raise RelayForwardError(f"'{first}' is this credential's own site")
            # A forward already stored was checked when it was added.
            if first in kept and first in broken:
                continue
            if first not in forwards:
                why = (
                    f"can't be checked while {unread_files([first])} can't be read"
                    if first in broken
                    else "is not a relay credential"
                )
                raise RelayForwardError(f"'{first}' {why}")
            seen, left = {first}, [first]
            while left:
                site = left.pop()
                if site in broken and first not in kept:
                    raise RelayForwardError(
                        f"'{first}' can't be checked while {unread_files([site])} can't be read"
                    )
                onward = forwards.get(site, [])
                if credential.name in onward:
                    raise RelayForwardError(f"'{first}' forwards back to '{credential.name}'")
                left.extend(site for site in onward if site not in seen)
                seen.update(onward)

    def put(
        self,
        credential: IngestCredential,
        *,
        new: bool = False,
        current: IngestCredential | None = None,
        admit: Callable[[], None] | None = None,
        revoke: Callable[[], None] | None = None,
        close: bool = True,
        left_closed: Callable[[frozenset[IngestListener]], None] | None = None,
    ) -> frozenset[IngestListener]:
        """Create or replace *credential*, closing the listeners it adds first.

        A write that is refused opens again what it closed, where the list can be written.

        Args:
            credential: The credential to store.
            new: Store it only where no credential has its id.
            current: Store it only where the stored credential is still this one.
            admit: Called while no other credential write or org delete can land, before
                a listener closes and again before the record is placed. What it raises
                refuses the write.
            revoke: Called after ``admit``, to take a token off before the record drops it.
            close: False leaves the closed list as it is, for a writer who may not change
                it, and ``admit`` then has to refuse a listener that needs no token.
            left_closed: Called with the listeners a refused write could not open again.

        Returns:
            The listeners that needed no token until this write.

        Raises:
            CredentialIdTakenError: Another org owns a credential with this id.
            CredentialChangedError: ``new`` and one is stored, the stored one is not
                ``current``, or it moved while the list was being written.
            RevokedCredentialChangedError: It moved while ``revoke`` ran, and is kept.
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
        stops = dropped
        if held is not None:
            stops = self._unlisting(held, dropped, credential)
        record = credential.model_dump(mode="json", exclude={"name"}, exclude_none=True)
        added = frozenset(credential.listeners) - frozenset(held.listeners if held else ())
        # Written out first, so a disk that refuses the record closes nothing. It takes its
        # place after the list is stored, so a crash between the two leaves listeners closed.
        with yaml_staged(record, self._path(credential)) as place, self._lock:
            self._require_unmoved(credential.name, held)
            if admit is not None:
                admit()
            # Under the lock, so no other write can rely on a listener this one opens again.
            closed = self._listing(credential, added) if close else frozenset()
            try:
                self._require_unmoved(credential.name, held)
                if closed and admit is not None:
                    # Storing the list can bring in a source delete merged on the forge.
                    admit()
                if revoke is not None:
                    revoke()
                    # A writer that takes no lock, such as an editor, may have changed it.
                    if self.get(credential.name) != held:
                        raise RevokedCredentialChangedError(
                            f"Ingest credential '{credential.name}' changed"
                        )
                if stops:
                    self._narrow(credential, held)
                try:
                    place()
                except OSError as exc:
                    if not stops:
                        raise
                    raise RecordNotChangedError(
                        f"Ingest credential '{credential.name}' not stored"
                    ) from exc
            except Exception:
                left = self._reopening(closed)
                if left and left_closed is not None:
                    left_closed(left)
                raise
        self._changed(credential.org)
        return closed

    def _narrow(self, credential: IngestCredential, held: IngestCredential | None) -> None:
        """Take the token off the listeners *credential* drops, putting it back where that fails."""
        try:
            self._revoking(credential)
            # A writer that takes no lock, such as an editor, may have changed it.
            self._require_unmoved(credential.name, held)
        except Exception:
            self._changed(credential.org)
            raise

    def delete(
        self,
        name: str,
        *,
        current: IngestCredential | None = None,
        hold: bool = True,
        admit: Callable[[], None] | None = None,
        revoke: Callable[[], None] | None = None,
        notify: bool = True,
    ) -> None:
        """Remove the credential named *name*.

        Args:
            name: The credential id.
            current: Remove it only where the stored credential is still this one.
            hold: Close its listeners first. False where the caller has, or where its
                token was never handed out.
            admit: Called once no other credential write can land before this one. What it
                raises refuses the delete.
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
            if admit is not None:
                admit()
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
