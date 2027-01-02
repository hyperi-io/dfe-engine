#  Project:      dfe-engine
#  File:         orgs/registry.py
#  Purpose:      YAML-backed CRUD store for customer organisations
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""YAML-backed org registry for customer organisation management.

Orgs are stored as individual YAML files: ``{orgs_dir}/{name}.yaml``.
The org name is the filename stem -- it is NOT written into the YAML body.

Usage::

    from pathlib import Path
    from dfe_engine.orgs.registry import OrgRegistry

    registry = OrgRegistry(Path("/etc/dfe/orgs"))
    registry.create("acme", org_ids=["acme", "acme-sub"])
    org = registry.get("acme")
    registry.update("acme", display_name="Acme Corp")
    registry.delete("acme")
"""

import builtins
import fcntl
import hashlib
import os
import re
from collections.abc import Callable, Collection, Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ruamel.yaml.error import YAMLError
from scalo.logger import logger

from dfe_engine.delete_marks import DeleteMarks, SavedObjectsLeftError
from dfe_engine.orgs.credential_lock import DEFAULT_TIMEOUT_SECONDS, CredentialLock
from dfe_engine.orgs.ingest_credentials import (
    SYNTHETIC_DATA_CREDENTIAL,
    IngestCredential,
    IngestCredentialRegistry,
    IngestListener,
    RecordNotChangedError,
    unread_files,
)
from dfe_engine.orgs.models import (
    ORG_NAME_PATTERN,
    UNASSIGNED_ORG_ID,
    UNASSIGNED_REFUSAL,
    HomeOrgError,
    Org,
)
from dfe_engine.orgs.tenant_scope import colliding_org, collision_refusal, org_tenant_ids
from dfe_engine.orgs.token_listeners import ENGINE_ACTOR, TokenListenerStore
from dfe_engine.yaml_utils import contained_yaml_file, yaml_dump, yaml_load_cached

if TYPE_CHECKING:
    # The store reads gitcrud, which loads settings, which loads this package.
    from dfe_engine.orgs.home import HomeOrgStore


class OrgBoundError(ValueError):
    """Another org's ingest credential still names the org a delete does."""


class OrgExistsError(ValueError):
    """An org with the name a create names is already stored."""


class OrgChangedError(ValueError):
    """The stored org moved while a write was waiting on the closed-listener list."""


class UnreadableOrgError(RuntimeError):
    """A request needs an org file that does not load.

    Not a ``ValueError`` or ``KeyError``, which callers read as a bad request or an absent org.
    """

    def __init__(self, names: builtins.list[str]) -> None:
        files = ", ".join(f"'{name}.yaml'" for name in names)
        super().__init__(f"Org file {files} does not load")


# What reading and validating an org file raises. An empty file raises TypeError.
_LOAD_ERRORS = (OSError, RecursionError, TypeError, ValueError, YAMLError)

# Every write puts these in an org's file, so one lacking any has been cut short or half edited.
_WRITTEN_FIELDS = frozenset(Org.model_fields) - {"name"}


class UnassignedTenantError(ValueError):
    """A stored org holds the tenant id of records that name no org."""


class OrgIdsMovedError(OrgChangedError):
    """The org's tenant ids changed between the caller's read and the write."""


class OrgRegistry:
    """YAML-backed store for customer organisations.

    Each org is a ``{name}.yaml`` file in ``orgs_dir``.
    The name is derived from the filename stem and is never stored
    inside the YAML body.

    The ingest credentials the orgs own are stored beside them, in
    ``{orgs_dir}/ingest-credentials``, and their writes call the same listeners.
    """

    def __init__(
        self, orgs_dir: Path, *, lock_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    ) -> None:
        self._dir = Path(orgs_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        # The deletes whose leftovers are not all gone.
        self.deletes = DeleteMarks(self._dir)
        self._listeners: list[Callable[[], None]] = []
        # What a lock timeout left undone, and who to ask to run it. The app sets the second.
        self._left: dict[str, Callable[[], object]] = {}
        self.on_left: Callable[[], None] | None = None
        self._removal_listeners: list[Callable[[IngestCredential], None]] = []
        self._revoker: Callable[[Callable[[Any], Any]], object] | None = None
        # Held by every bearer secret sync and credential write, one at a time across every
        # engine on this directory.
        self.bearer_lock = CredentialLock(
            self._dir / ".ingest-credentials.lock", timeout_seconds=lock_timeout_seconds
        )
        self.ingest_credentials = IngestCredentialRegistry(
            self._dir / "ingest-credentials",
            self._changed,
            self._credential_removed,
            self._credential_listing,
            self._credential_unlisting,
            self._credential_revoking,
            self.reopen_listeners,
            self.bearer_lock,
        )
        # The listeners that need a token. The app gives it the deploy repo.
        self.token_listeners = TokenListenerStore(config_dir=self._dir.parent, crud=None)
        # Where your org is named. None leaves the registry with no org of its own.
        self.home: HomeOrgStore | None = None
        # The files reported as not loading, so each is logged once until it loads again.
        self._reported: set[str] = set()
        # The digest of each file that failed twice, which is not parsed again while it matches.
        self._failed: dict[str, bytes] = {}
        # The orgs last reported as claiming one tenant id, so each clash is logged once.
        self._clash: frozenset[str] = frozenset()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def on_change(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` after every create, update and delete this registry makes.

        Every writer goes through here -- the API, the org lifecycle, the startup
        and e2e seeds -- so a listener cannot miss one. A listener that raises is
        logged and never fails the write.
        """
        self._listeners.append(listener)

    def _changed(self, name: str) -> None:
        """Tell every listener an org changed."""
        for listener in self._listeners:
            try:
                listener()
            except Exception as exc:
                logger.warning("org change listener failed", org=name, error=str(exc))

    def on_credential_removed(self, listener: Callable[[IngestCredential], None]) -> None:
        """Call ``listener`` with every ingest credential deleted, as it was stored.

        An org delete's cascade counts. A listener that raises is logged and never
        fails the delete.
        """
        self._removal_listeners.append(listener)

    def _credential_removed(self, credential: IngestCredential) -> None:
        for listener in self._removal_listeners:
            try:
                listener(credential)
            except Exception as exc:
                logger.warning(
                    "ingest credential removal listener failed",
                    ingest_id=credential.name,
                    error=str(exc),
                )

    def on_revoke(self, revoker: Callable[[Callable[[Any], Any]], object]) -> None:
        """Call *revoker* ahead of a write that takes tokens away, with what the write will do.

        The change it is given turns the ``Tenancy`` stored now into the one the write leaves.
        What it raises refuses the write, so a record never runs ahead of the receiver.
        """
        self._revoker = revoker

    def revoke_org(self, name: str) -> None:
        """Take org *name*'s tokens off the receiver, before it is disabled or deleted.

        An org disabled already is checked too, since its token may still be there.

        Raises:
            SecretsError: The secrets backend or mirror Secret refused, so change nothing.
        """
        if self._revoker is None:
            return
        found, broken = self.ingest_credentials.scan()
        # A file that does not load may be this org's, and a site that writes to this org
        # alone is left out of the bindings with it.
        if broken or any(
            c.org == name or (c.relay is not None and name in c.named_orgs()) for c in found
        ):
            self._revoker(lambda tenancy: tenancy.without_org(name))

    def revoke_dropped(self) -> None:
        """Rewrite the bearer secrets once a token's own secret is dropped, before its record goes.

        Raises:
            SecretsError: The secrets backend or mirror Secret refused, so change nothing.
        """
        if self._revoker is not None:
            self._revoker(lambda tenancy: tenancy)

    def _credential_revoking(self, credential: IngestCredential) -> None:
        """Take the token off the listeners *credential* is about to drop."""
        if self._revoker is not None:
            self._revoker(lambda tenancy: tenancy.narrowed(credential))

    def _credential_listing(
        self, credential: IngestCredential, added: frozenset[IngestListener]
    ) -> frozenset[IngestListener]:
        """Close the listeners a write *added* to *credential*, the engine's own closing none."""
        if credential.name == SYNTHETIC_DATA_CREDENTIAL or not added:
            return frozenset()
        return self.token_listeners.require(added)

    def reopen_listeners(self, closed: frozenset[IngestListener]) -> frozenset[IngestListener]:
        """Open the listeners a refused credential write *closed*. Never raises.

        Returns:
            Those still closed, because the list could not be written.
        """
        if not closed:
            return closed
        try:
            self.token_listeners.release(closed, actor=ENGINE_ACTOR)
        except Exception as exc:  # the write's own failure must reach the caller
            logger.error(
                "a refused credential write left listeners closed",
                listeners=sorted(closed),
                error=str(exc),
            )
            return closed
        return frozenset()

    def _credential_unlisting(
        self,
        credential: IngestCredential,
        listeners: frozenset[IngestListener],
        after: IngestCredential | None = None,
    ) -> frozenset[IngestListener]:
        """Close what *credential* stops being accepted on, before the write that does it.

        Args:
            credential: The credential as stored.
            listeners: Those it drops.
            after: What an edit leaves in its place, None for a delete.

        Returns:
            *listeners*, and those of each site the edit leaves the receiver refusing.
        """
        lost: frozenset[IngestListener] = frozenset()
        if after is not None and credential.relay is not None:
            lost = self._lost_listeners(lambda tenancy: tenancy.narrowed(after))
        if credential.name == SYNTHETIC_DATA_CREDENTIAL:
            return listeners | lost
        org = self.get(credential.org)
        own = listeners if org is not None and org.enabled else frozenset()
        self.token_listeners.hold(own | lost)
        return listeners | lost

    def _lost_listeners(self, change: Callable[[Any], Any]) -> frozenset[IngestListener]:
        """The listeners of each credential accepted now and refused once *change* is made."""
        # Imported here: both modules import this one.
        from dfe_engine.orgs.ingest_tokens import accepted_credentials
        from dfe_engine.orgs.tenancy import Tenancy

        tenancy = Tenancy.read(self)
        kept = {c.name for c in accepted_credentials(change(tenancy))}
        return frozenset(
            listener
            for c in accepted_credentials(tenancy)
            if c.name != SYNTHETIC_DATA_CREDENTIAL and c.name not in kept
            for listener in c.listeners
        )

    def hold_listeners(
        self, name: str, *, held: frozenset[IngestListener] = frozenset()
    ) -> frozenset[IngestListener]:
        """Close the listeners of every credential that goes with org *name*, ahead of that.

        Those are its own, and each site that is refused once it is disabled or deleted.

        Args:
            name: The org.
            held: Listeners the caller has confirmed, which are not asked for again.

        Returns:
            Every listener now confirmed, *held* included.

        Raises:
            ListenersNotStoredError: The list could not be shown to hold the rest.
        """
        org = self.get(name)
        if org is None or not org.enabled:
            return held
        listed = frozenset(
            listener
            for credential in self.ingest_credentials.owned_by(name)
            if credential.name != SYNTHETIC_DATA_CREDENTIAL
            for listener in credential.listeners
        ) | self._lost_listeners(lambda tenancy: tenancy.without_org(name))
        self.token_listeners.hold(listed - held)
        return held | listed

    @contextmanager
    def deleting(self, name: str) -> Generator[None]:
        """Keep every engine on this directory from naming org *name* in a new credential."""
        if re.fullmatch(ORG_NAME_PATTERN, name) is None:
            yield
            return
        # NFS takes a shared lock only on a readable file and an exclusive one on a writable file.
        with self._delete_lock(name).open("a+") as held:
            # Shared, so two deletes of one org do not wait on each other.
            fcntl.flock(held, fcntl.LOCK_SH)
            yield

    def being_deleted(self, name: str) -> bool:
        """Whether a delete of org *name* is under way on any engine."""
        try:
            lock = self._delete_lock(name).open("r+")
        except FileNotFoundError:
            return False
        # One probe at a time, since two exclusive tries read each other as a delete.
        with lock, (self._dir / f".{name}.probe.lock").open("a+") as turn:
            fcntl.flock(turn, fcntl.LOCK_EX)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
        return False

    def _delete_lock(self, name: str) -> Path:
        return self._dir / f".{name}.delete.lock"

    def leave(self, key: str, work: Callable[[], object]) -> None:
        """Keep *work*, which the lock stopped, to be run again. One *key* is kept once."""
        self._left[key] = work
        if self.on_left is not None:
            self.on_left()

    @property
    def has_left(self) -> bool:
        """Whether anything a lock timeout stopped is still to be run."""
        return bool(self._left)

    def finish_left(self) -> None:
        """Run what a lock timeout stopped.

        What raises is kept for the next run, and the first error is raised once the rest
        have run.
        """
        errors: builtins.list[Exception] = []
        for key in list(self._left):
            # Taken out first, so a timeout during the run is kept for the next.
            work = self._left.pop(key)
            try:
                work()
            except Exception as exc:  # raised below
                self._left.setdefault(key, work)
                errors.append(exc)
        if errors:
            raise errors[0]

    def _require_free_ids(self, name: str, org_ids: builtins.list[str]) -> None:
        """Raise ``ValueError`` where another org holds *name* or one of *org_ids*."""
        other = self.holder_of(name, org_ids)
        if other is not None:
            raise ValueError(collision_refusal(name=name, org_ids=org_ids, other=other)[0])

    def holder_of(self, name: str, org_ids: builtins.list[str] | None) -> Org | None:
        """The org other than *name* that holds *name* or one of *org_ids*, or None.

        Raises:
            UnreadableOrgError: An org file that does not load may hold one.
        """
        orgs, unreadable = self._read_all()
        wanted = {name, *(org_ids or [])}
        if may := [
            other
            for other in sorted(unreadable - {name})
            if other in wanted or may_name(self._dir / f"{other}.yaml", wanted, _WRITTEN_FIELDS)
        ]:
            raise UnreadableOrgError(may)
        return colliding_org(name, org_ids or [], orgs)

    def require_explained_ids(self, name: str, org_ids: builtins.list[str]) -> None:
        """Raise ``SavedObjectsLeftError`` where a mark can't be read and *name* takes a new id.

        A tenant id its record doesn't hold may be one the unread mark noted, with a deleted
        org's saved objects still under it.
        """
        org = self.get(name)
        held = set(org_tenant_ids(org)) if org is not None else set()
        if set(org_ids or [name]) - held:
            self.deletes.require_readable()

    def _require_unclaimed(self, name: str, org_ids: builtins.list[str]) -> None:
        """Raise ``SavedObjectsLeftError`` where another org's delete mark notes a new id.

        Asked under the write lock, which a delete holds to take its record away.
        """
        org = self.get(name)
        held = set(org_tenant_ids(org)) if org is not None else set()
        # A new org takes its own name whatever ids it is given.
        taken = (set(org_ids or [name]) | ({name} if org is None else set())) - held
        if left := [mark for mark in self.deletes.claimed(taken) if mark != name]:
            raise SavedObjectsLeftError(f"org '{left[0]}'")

    def create(
        self,
        name: str,
        org_ids: builtins.list[str] | None = None,
        display_name: str = "",
    ) -> Org:
        """Create a new organisation.

        Args:
            name: Unique org name (used as filename stem).
            org_ids: Tenant IDs for ClickHouse row-level security.
            display_name: Human-readable label.

        Returns:
            The newly created Org.

        Raises:
            OrgExistsError: If an org with this name already exists.
            ValueError: If the name is not a valid org name, the name or any tenant
                id collides with another org's name or tenant ids, or a tenant id
                does not match ``TENANT_ID_PATTERN``.
        """
        if re.fullmatch(ORG_NAME_PATTERN, name) is None:
            raise ValueError(f"Invalid org name: {name!r}")
        path = self._path(name)
        # Checked and written under the lock every engine takes to write an org.
        with self.bearer_lock:
            if self.get(name) is not None:
                raise OrgExistsError(f"Org already exists: {name}")
            if UNASSIGNED_ORG_ID in (name, *(org_ids or [])):
                raise ValueError(UNASSIGNED_REFUSAL)
            self._require_free_ids(name, org_ids or [])
            self.require_explained_ids(name, org_ids or [])
            self._require_unclaimed(name, org_ids or [])

            now = _now()
            org = Org(
                name=name,
                display_name=display_name,
                # An org always carries an ID: with none given, its name.
                org_ids=org_ids or [name],
                enabled=True,
                created_at=now,
                updated_at=now,
            )
            self._write(path, org)
        self._changed(name)
        return org

    def get(self, name: str) -> Org | None:
        """Return the org for *name*, or None if not found.

        Args:
            name: Org name to look up.

        Returns:
            Org if found, None otherwise.

        Raises:
            UnreadableOrgError: Its file does not load, or another org claims one of its
                tenant ids.
        """
        try:
            path = self._path(name)
        except KeyError:
            return None
        org = self._load(path)
        if org is not None and name in self._claiming_one_id(self._read_all()[0]):
            raise UnreadableOrgError([name])
        return org

    def list(self) -> builtins.list[Org]:
        """Return the orgs whose files load.

        Returns:
            List of Org objects (sorted by filename).
        """
        return self.snapshot()[0]

    def snapshot(self) -> tuple[builtins.list[Org], frozenset[str]]:
        """The orgs whose files load, and the names of those whose files do not, in one read.

        Orgs claiming one tenant id count as not loading, since neither's rows can be told apart.
        """
        orgs, unreadable = self._read_all()
        clashing = self._claiming_one_id(orgs)
        return [org for org in orgs if org.name not in clashing], unreadable | clashing

    def _read_all(self) -> tuple[builtins.list[Org], frozenset[str]]:
        """Every org whose file parses, and the names of the files that do not."""
        orgs: builtins.list[Org] = []
        unreadable: set[str] = set()
        # Not glob, which reads a directory that can't be listed as an empty one.
        try:
            files = sorted(f for f in os.listdir(self._dir) if f.endswith(".yaml"))
        except FileNotFoundError:
            files = []
        for path in (self._dir / f for f in files):
            try:
                org = self._load(path)
            except UnreadableOrgError:
                unreadable.add(path.stem)
                continue
            if org is not None:
                orgs.append(org)
        return orgs, frozenset(unreadable)

    def _claiming_one_id(self, orgs: builtins.list[Org]) -> frozenset[str]:
        """The names of the orgs that declare a tenant id another of *orgs* declares."""
        holders: dict[str, set[str]] = {}
        for org in orgs:
            for tenant in org_tenant_ids(org):
                holders.setdefault(tenant, set()).add(org.name)
        shared = {tenant: names for tenant, names in holders.items() if len(names) > 1}
        clashing = frozenset().union(*shared.values())
        if clashing and clashing != self._clash:
            logger.error(
                "orgs claim one tenant id, so each is skipped until their files are fixed",
                orgs=sorted(clashing),
                tenant_ids=sorted(shared),
            )
        self._clash = clashing
        return clashing

    def clashing(self) -> frozenset[str]:
        """The names the last read skipped for claiming one tenant id."""
        return self._clash

    def unreadable(self) -> frozenset[str]:
        """The names of the orgs whose files do not load."""
        return self.snapshot()[1]

    def require_readable(self) -> None:
        """Raise ``UnreadableOrgError`` while any org file does not load."""
        if names := self.unreadable():
            raise UnreadableOrgError(sorted(names))

    def update(
        self,
        name: str,
        *,
        held: frozenset[IngestListener] = frozenset(),
        read_ids: builtins.list[str] | None = None,
        **fields: object,
    ) -> Org:
        """Update mutable fields on an existing org.

        Permitted fields: ``display_name``, ``org_ids``, ``enabled``.

        Args:
            name: Org to update.
            held: For a disable, the listeners the caller has confirmed closed.
            read_ids: The ``org_ids`` the caller read, to write only while they are unchanged.
            **fields: Fields to update.

        Returns:
            The updated Org.

        Raises:
            KeyError: If no org with *name* exists.
            HomeOrgError: If the update would disable your org.
            ListenersNotStoredError: If a disable's listeners could not be closed first.
            OrgChangedError: If the org moved while a disable was closing them, or has gone.
            SecretsError: If a disable's tokens could not be taken off the receiver, or
                another engine's credential write did not end in time.
            RecordNotChangedError: If the disk refused a disable once they were.
            ValueError: If the update's tenant ids collide with another org's
                name or tenant ids, or one does not match ``TENANT_ID_PATTERN``.
        """
        path = self._path(name)
        before = self._load(path)
        if before is None:
            raise KeyError(name)
        org = before
        self.refuse_home_update(after=org.model_copy(update=fields))

        new_org_ids = fields.get("org_ids")
        if isinstance(new_org_ids, list) and UNASSIGNED_ORG_ID in new_org_ids:
            raise ValueError(UNASSIGNED_REFUSAL)
        if isinstance(new_org_ids, list):
            self._require_free_ids(name, new_org_ids)

        update_dict: dict[str, object] = {}
        if "display_name" in fields:
            update_dict["display_name"] = fields["display_name"]
        if "org_ids" in fields:
            update_dict["org_ids"] = fields["org_ids"] or [name]
        if "enabled" in fields:
            update_dict["enabled"] = fields["enabled"]

        update_dict["updated_at"] = _now()
        org = Org.model_validate({**org.model_dump(), **update_dict})
        if not org.enabled:
            self.hold_listeners(name, held=held)
            self._require_unmoved(name, before)
        disabling = fields.get("enabled") is False
        with self.bearer_lock:
            if read_ids is not None:
                stored = self.get(name)
                if stored is None or stored.org_ids != read_ids:
                    raise OrgIdsMovedError(f"Org '{name}' changed")
            if isinstance(new_org_ids, list):
                # Again under the lock, or another engine's write gives one id to two orgs.
                self._require_free_ids(name, new_org_ids)
                self.require_explained_ids(name, new_org_ids)
                self._require_unclaimed(name, new_org_ids)
            if disabling:
                self.revoke_org(name)
                try:
                    self._require_unmoved(name, before)
                except OrgChangedError:
                    # The revoke took a still-enabled org's tokens off.
                    self._changed(name)
                    raise
            else:
                # Read again under the lock, which every engine takes to write it.
                stored = self.get(name)
                if stored is None:
                    raise OrgChangedError(f"Org '{name}' changed")
                org = Org.model_validate({**stored.model_dump(), **update_dict})
            try:
                self._write(path, org)
            except OSError as exc:
                if not disabling:
                    raise
                raise RecordNotChangedError(f"Org '{name}' not disabled") from exc
        self._changed(name)
        return org

    def _require_unmoved(self, name: str, before: Org) -> None:
        """Raise ``OrgChangedError`` when the stored org is no longer *before*."""
        if self.get(name) != before:
            raise OrgChangedError(f"Org '{name}' changed")

    def delete(
        self,
        name: str,
        *,
        held: frozenset[IngestListener] = frozenset(),
        read: Org | None = None,
    ) -> None:
        """Remove an org, and the ingest credentials it owns with it.

        Args:
            name: Org to delete.
            held: Listeners the caller has confirmed closed.
            read: The org as the caller read it, to remove only that one with those ids.

        Raises:
            KeyError: If no org with *name* exists, or *read* has since been replaced.
            OrgIdsMovedError: If its tenant ids are no longer those of *read*.
            HomeOrgError: If *name* is your org.
            OrgBoundError: If another org's ingest credential binds *name*, writes to it, or
                forwards to a site it owns.
            ListenersNotStoredError: If its listeners could not be closed first.
            SecretsError: If its tokens could not be taken off the receiver.
            RecordNotChangedError: If the disk kept the org or one of its credentials.
        """
        self.refuse_home_delete(name=name)
        path = self._path(name)
        if self.get(name) is None:
            raise KeyError(name)
        refuse_bound_delete(name, self.ingest_credentials)
        self.hold_listeners(name, held=held)
        with self.bearer_lock:
            stored = self.get(name)
            if stored is None or (read is not None and stored.created_at != read.created_at):
                raise KeyError(name)
            if read is not None and stored.org_ids != read.org_ids:
                raise OrgIdsMovedError(f"Org '{name}' changed")
            # Checked again under the lock, which a credential write takes too.
            refuse_bound_delete(name, self.ingest_credentials)
            self.revoke_org(name)
            # Told once at the end: a listener told part way would write the rest back.
            for credential in self.ingest_credentials.owned_by(name):
                self.ingest_credentials.delete(credential.name, hold=False, notify=False)
            try:
                path.unlink()
            except OSError as exc:
                raise RecordNotChangedError(f"Org '{name}' not removed") from exc
        self._changed(name)

    def holds(self, name: str) -> bool:
        """Whether a file is there for org *name*, loadable or not."""
        try:
            self._path(name).lstat()
        except FileNotFoundError:
            return False
        return True

    def remove_left_credentials(self, name: str) -> builtins.list[str]:
        """Remove the ingest credentials left under *name*, which has no record, with their tokens.

        Returns:
            The ids removed.

        Raises:
            SecretsError: The secrets backend or mirror Secret refused, so nothing is removed.
        """
        with self.bearer_lock:
            # Looked at under the lock, or an org another engine has just made loses its own.
            if self.holds(name):
                return []
            left = [c.name for c in self.ingest_credentials.list() if c.org == name]
            if left:
                # With no record for the org, the secrets as compiled now leave its tokens out.
                self.revoke_dropped()
                for credential in left:
                    self.ingest_credentials.delete(credential, hold=False, notify=False)
        return left

    def home_name(self) -> str | None:
        """Your org's name as its doc names it, None with no store or none named. Raises ``ValueError`` when the doc cannot be read."""
        return self.home.get() if self.home is not None else None

    def home_name_known(self) -> str | None:
        """Your org's name as this replica last read or wrote it, for a caller that must not wait on the deploy repo."""
        return self.home.known if self.home is not None else None

    def refuse_home_delete(self, *, name: str) -> None:
        """Raise ``HomeOrgError`` when *name* is your org, which records naming no org land in."""
        if self._is_home(name=name):
            raise HomeOrgError(
                f"Org {name!r} is your organisation: name another one as yours before deleting it"
            )

    def refuse_home_update(self, *, after: Org) -> None:
        """Raise ``HomeOrgError`` when *after*, the org as an update would write it, is your org disabled."""
        if (not (after.enabled)) and self._is_home(name=after.name):
            raise HomeOrgError(f"Org {after.name!r} is your organisation and cannot be disabled")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_home(self, *, name: str) -> bool:
        """Whether *name* is your org. An unreadable doc refuses with ``HomeOrgError``, since it may name *name*."""
        try:
            return self.home_name() == name
        except ValueError as exc:
            raise HomeOrgError(
                f"Your organisation cannot be read, so no org is deleted or disabled until "
                f"PUT /api/v1/system/organisation replaces its doc: {exc}"
            ) from exc

    def _path(self, name: str) -> Path:
        """The file org *name* lives in.

        Raises:
            KeyError: No org can hold *name*, or its file resolves outside the
                directory, so it is looked up nowhere.
        """
        if re.fullmatch(ORG_NAME_PATTERN, name) is None:
            raise KeyError(name)
        path = contained_yaml_file(self._dir, name)
        if path is None:
            raise KeyError(name)
        return path

    def _load(self, path: Path) -> Org | None:
        """Load an Org from a YAML file, None when there is no file.

        The name is derived from the filename stem -- it is not stored
        inside the YAML body.

        Raises:
            UnreadableOrgError: The file is there and does not load.
        """
        # Taken ahead of the parse, and only for a file that has failed before.
        seen = _digest(path) if path.name in self._reported else None
        if seen is not None and self._failed.get(path.name) == seen:
            raise UnreadableOrgError([path.stem])
        try:
            data: dict = yaml_load_cached(path)
            data["name"] = path.stem
            if missing := _WRITTEN_FIELDS - data.keys():
                raise ValueError(f"Org file lacks {', '.join(sorted(missing))}")
            org = Org.model_validate(data)
            if UNASSIGNED_ORG_ID in org_tenant_ids(org):
                raise UnassignedTenantError(UNASSIGNED_REFUSAL)
        except _LOAD_ERRORS as exc:
            # A link to nothing is a broken file, not an org that was never there.
            if isinstance(exc, FileNotFoundError) and not path.is_symlink():
                return None
            if path.name not in self._reported:
                self._reported.add(path.name)
                # The class alone: a parse error's text can quote the file.
                logger.error(
                    "org file does not load, so its org is skipped until it is fixed",
                    file=str(path),
                    error_type=type(exc).__name__,
                )
            if seen is not None and not isinstance(exc, OSError):
                self._failed[path.name] = seen
            raise UnreadableOrgError([path.stem]) from exc
        self._reported.discard(path.name)
        self._failed.pop(path.name, None)
        return org

    def _write(self, path: Path, org: Org) -> None:
        """Persist an Org to YAML, omitting the name field."""
        data = org.model_dump(exclude={"name"})
        yaml_dump(data, path)


# ------------------------------------------------------------------
# Module-level helpers
# ------------------------------------------------------------------


def refuse_bound_delete(name: str, credentials: IngestCredentialRegistry) -> None:
    """Refuse to delete an org another org's ingest credential still binds or writes to.

    Its records would otherwise be held to an org that no longer exists.

    Raises:
        OrgBoundError: Naming each credential that binds *name* or writes to it, each
            site another org's site forwards to, or each file that does not load.
    """
    if broken := credentials.scan()[1]:
        raise OrgBoundError(
            f"Org '{name}' may be named by {unread_files(broken)}, which can't be read: fix "
            "or remove it first"
        )
    binding = credentials.binding(name)
    if binding:
        held = ", ".join(f"'{c.name}' of org '{c.org}'" for c in binding)
        raise OrgBoundError(
            f"Org '{name}' is bound by ingest credential {held}: take it out of their orgs or "
            "writes first"
        )
    forwarded = {
        site
        for c in credentials.list()
        if c.relay is not None and c.org != name
        for site in c.relay.forwards
    }
    if sites := [c.name for c in credentials.owned_by(name) if c.name in forwarded]:
        raise OrgBoundError(
            f"Org '{name}' owns sites another org's site forwards to: {', '.join(sites)}. "
            "Take them out of its forwards first"
        )


def may_name(path: Path, words: Iterable[str], fields: Collection[str] = ()) -> bool:
    """Whether the damaged file at *path* may name one of *words*.

    Args:
        path: The file.
        words: The names looked for.
        fields: Those every whole file of its kind has, so one lacking any was cut short.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return True  # what it names can't be told
    # Nor can it from a file emptied, zeroed or cut short.
    if not text.strip() or "\0" in text:
        return True
    missing = [field for field in fields if re.search(rf"(?m)^{field}:", text) is None]
    if missing or (fields and not text.endswith("\n")):
        return True
    either = "|".join(re.escape(word) for word in sorted(words))
    return re.search(rf"(?<![\w.-])(?:{either})(?![\w.-])", text) is not None


def _digest(path: Path) -> bytes | None:
    """The digest of *path*'s bytes, None where they can't be read."""
    try:
        return hashlib.sha256(path.read_bytes()).digest()
    except OSError:
        return None


def _now() -> str:
    """Return the current UTC time as an ISO 8601 string."""
    return datetime.now(UTC).isoformat()
