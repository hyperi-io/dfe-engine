#  Project:      dfe-engine
#  File:         orgs/tenancy.py
#  Purpose:      The tenancy facts the engine compiles into every data-plane app
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""What the data-plane apps are told about tenancy.

A record's tenant is its ``_org_id``. A record that names none takes your org's first
tenant id, the organisation running the deployment, so a hunt for your org reads it.
With no org named as yours it takes ``unassigned``, which no org may hold. Every app
carries ``default_org_id`` and the engine compiles the same value into each of them.
dfe-receiver also carries ``ingest_bindings``, the orgs each ingest credential's
records may land in, and dfe-fetcher the one tenant the source it polls belongs to.
All of it is compiled from a :class:`Tenancy` read once per compile, so the apps
never disagree about which org a tenant id is.
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.orgs.ingest_credentials import (
    BEARER_LISTENERS,
    IngestCredential,
    IngestListener,
)
from dfe_engine.orgs.models import UNASSIGNED_ORG_ID, Org
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.orgs.tenant_scope import org_tenant_ids

if TYPE_CHECKING:
    from dfe_engine.appmgmt.contract import AppContract

RECEIVER = "dfe-receiver"


class UnknownOrgError(KeyError):
    """A compile names an org the registry does not hold."""


def reads_relay(receiver: AppContract) -> bool:
    """Whether dfe-receiver takes a ``relay`` block, judged by *receiver*, its config contract.

    With no contract mounted nothing is judged, as for every other app config.
    """
    from dfe_engine.appmgmt import contract

    # The receiver stops on a binding key it does not read.
    return not receiver.available or contract.reads_key(
        receiver, "ingest_bindings.credentials.any.relay"
    )


def _deployed_reads_relay() -> bool:
    """:func:`reads_relay` of the mounted contract, False while it cannot be read."""
    from dfe_engine.appmgmt import contract

    try:
        return reads_relay(contract.contract(RECEIVER))
    except contract.ContractError as exc:
        logger.error("dfe-receiver's config contract cannot be read", error=str(exc))
        return False


def _settled(
    read: Callable[[], tuple[list[IngestCredential], frozenset[str]]],
) -> tuple[tuple[IngestCredential, ...], frozenset[str]]:
    """The credentials as they stood at one moment, which one pass over their files can miss."""
    seen = read()
    while (now := read()) != seen:
        seen = now
    return tuple(seen[0]), seen[1]


@dataclass(frozen=True, slots=True)
class Tenancy:
    """The orgs, ingest credentials and your org that one compile reads.

    Attributes:
        orgs: Every registered org.
        credentials: Every ingest credential.
        home: Your org's name, None while none is named.
        token_listeners: The listeners stored as needing a token.
        unreadable: The names of the orgs whose files do not load, none of which is in ``orgs``.
        list_error: Why the closed list could not be read, so every listener is in
            ``token_listeners``.
        relays_read: Whether the deployed dfe-receiver takes a ``relay`` block.
        unreadable_credentials: The ids of the credential files that do not load, none
            of which is in ``credentials``.
        unread_files: Those files, whose text a source check reads.
    """

    orgs: tuple[Org, ...] = ()
    credentials: tuple[IngestCredential, ...] = ()
    home: str | None = None
    token_listeners: frozenset[IngestListener] = frozenset()
    unreadable: frozenset[str] = frozenset()
    list_error: Exception | None = None
    relays_read: bool = True
    unreadable_credentials: frozenset[str] = frozenset()
    unread_files: tuple[Path, ...] = ()

    @classmethod
    def read(cls, registry: OrgRegistry) -> Tenancy:
        """The registry's orgs, ingest credentials, your org and closed listeners, as they are now.

        An unreadable your-org doc reads as none named, so the compile still runs and
        a record naming no org lands under ``unassigned`` until the doc is replaced. An
        unreadable listener doc reads as every listener needing a token. While the deploy
        repo is out of reach your org is the one last read.
        """
        # Imported here: gitops loads the settings, which load this package.
        from dfe_engine.gitops.repo import GitopsRemoteError

        try:
            home = registry.home_name()
        except ValueError as exc:
            logger.warning(
                "your organisation cannot be read, records naming no org land unassigned",
                error=str(exc),
            )
            home = None
        except GitopsRemoteError as exc:
            home = registry.home_name_known()
            logger.warning(
                "your organisation was not read, the last name read stands",
                error=str(exc),
            )
        list_error = None
        try:
            closed = registry.token_listeners.get()
        except Exception as exc:  # whatever stops the read, no listener may open on it
            logger.error(
                "the closed ingest listeners cannot be read, every listener needs a token",
                error=str(exc),
            )
            closed = frozenset(BEARER_LISTENERS)
            list_error = exc
        orgs, unreadable = registry.snapshot()
        credentials, unreadable_credentials = _settled(registry.ingest_credentials.scan)
        relays_read = all(c.relay is None for c in credentials) or _deployed_reads_relay()
        return cls(
            orgs=tuple(orgs),
            unreadable=unreadable,
            credentials=credentials,
            relays_read=relays_read,
            home=home,
            token_listeners=closed,
            list_error=list_error,
            unreadable_credentials=unreadable_credentials,
            unread_files=tuple(registry.ingest_credentials.damaged())
            if unreadable_credentials
            else (),
        )

    def without_org(self, name: str) -> Tenancy:
        """This, as it will be once org *name* is disabled or deleted."""
        return replace(self, orgs=tuple(org for org in self.orgs if org.name != name))

    def touches_unreadable(self, credential: IngestCredential) -> bool:
        """Whether *credential* names an org whose file does not load."""
        return not self.unreadable.isdisjoint(credential.named_orgs())

    @property
    def takes_relays(self) -> bool:
        """Whether a relay credential exists and the deployed dfe-receiver reads one."""
        return self.relays_read and any(c.relay is not None for c in self.credentials)

    def relay_blocks(self, unread: Collection[str] = ()) -> dict[str, dict[str, Any]]:
        """Each site's ``relay`` block, for the sites with something left to write.

        An org that is disabled or gone leaves ``writes``, and a site with no block leaves
        every other's ``forwards``. dfe-receiver refuses to start on a block with neither,
        or on a forward to a site it does not hold. Empty where it reads no ``relay``.
        A name in *unread* is taken to be a site with a block.
        """
        if not self.relays_read:
            return {}
        enabled = {org.name for org in self.orgs if org.enabled}
        blocks: dict[str, dict[str, Any]] = {}
        for credential in self.credentials:
            if credential.relay is None or credential.org not in enabled:
                continue
            if self.touches_unreadable(credential):
                continue
            writes = []
            for entry in credential.relay.writes:
                if entry.org not in enabled:
                    continue
                writes.extend(
                    {"org": tenant, "sources": list(entry.sources)}
                    for tenant in dict.fromkeys(self.tenant_ids(entry.org))
                )
            blocks[credential.name] = {"writes": writes, "forwards": credential.relay.forwards}
        for name in unread:
            blocks[name] = {"writes": [], "forwards": [], "unread": True}
        while True:
            for block in blocks.values():
                block["forwards"] = [site for site in block["forwards"] if site in blocks]
            empty = [name for name, block in blocks.items() if not any(block.values())]
            if not empty:
                return blocks
            for name in empty:
                del blocks[name]

    def narrowed(self, credential: IngestCredential) -> Tenancy:
        """This, less what storing *credential* over the one of its id stops accepting."""
        edited = tuple(
            held.model_copy(
                update={
                    "listeners": [x for x in held.listeners if x in credential.listeners],
                    "relay": credential.relay,
                }
            )
            if held.name == credential.name
            else held
            for held in self.credentials
        )
        # A site the edit would bring into the bindings waits until its record is stored.
        bound = self.relay_blocks()
        return replace(
            self,
            credentials=tuple(c for c in edited if c.relay is None or c.name in bound),
        )

    def default_tenant_id(self) -> str:
        """The ``_org_id`` a record naming no org takes: your org's first tenant id.

        ``unassigned`` while no org is named as yours, or the one named is not a
        registered, enabled org, the only orgs a record may land in.
        """
        for registered in self.orgs:
            if registered.name == self.home and registered.enabled:
                return org_tenant_ids(registered)[0]
        return UNASSIGNED_ORG_ID

    def org(self, name: str) -> Org:
        """The registered org named *name*.

        Raises:
            UnknownOrgError: No registered org is named *name*.
        """
        for registered in self.orgs:
            if registered.name == name:
                return registered
        raise UnknownOrgError(name)

    def tenant_ids(self, org: str) -> list[str]:
        """The ``_org_id`` values the org named *org* owns, in declared order.

        Raises:
            UnknownOrgError: No registered org is named *org*.
        """
        return org_tenant_ids(self.org(org))

    def tenant_id(self, org: str | None) -> str:
        """The one ``_org_id`` a record bound to *org* is stamped with: its first tenant id.

        Args:
            org: An org name, or None for a record bound to no org (:meth:`default_tenant_id`).

        Raises:
            UnknownOrgError: No registered org is named *org*.
        """
        if org is None:
            return self.default_tenant_id()
        return self.tenant_ids(org)[0]


def default_tenant_id(tenancy: Tenancy | None) -> str:
    """The ``_org_id`` a record naming no org takes, ``unassigned`` for a caller holding no tenancy."""
    return tenancy.default_tenant_id() if tenancy is not None else UNASSIGNED_ORG_ID


def _binding(tenancy: Tenancy, credential: IngestCredential) -> dict[str, Any]:
    """One credential's ``ingest_bindings`` entry, as the tenant ids of its enabled orgs.

    A disabled default gives way to the owning org, which the caller has checked is
    enabled, so the default is always one of ``orgs``.

    Raises:
        UnknownOrgError: The credential binds an org the registry does not hold.
    """
    if credential.wec is not None:
        # dfe-receiver takes one tenant id for a row of Windows hosts, whatever the org holds.
        tenant = tenancy.tenant_id(credential.org)
        return {"orgs": [tenant], "default_org": tenant}
    orgs: list[str] = []
    for name in credential.orgs:
        if tenancy.org(name).enabled:
            orgs.extend(tenancy.tenant_ids(name))
    default = credential.default_org
    if not tenancy.org(default).enabled:
        default = credential.org
    return {"orgs": list(dict.fromkeys(orgs)), "default_org": tenancy.tenant_id(default)}


def without_relays(doc: Any) -> Any:
    """*doc* with every ``ingest_bindings`` entry that carries ``relay`` left out."""
    if not isinstance(doc, dict):
        return doc
    shown = {key: without_relays(value) for key, value in doc.items()}
    bindings = shown.get("ingest_bindings")
    if isinstance(bindings, dict) and isinstance(bound := bindings.get("credentials"), dict):
        plain = {
            name: entry
            for name, entry in bound.items()
            if not (isinstance(entry, dict) and "relay" in entry)
        }
        shown["ingest_bindings"] = {**bindings, "credentials": plain}
    return shown


def compile_ingest_bindings(tenancy: Tenancy) -> dict[str, Any]:
    """dfe-receiver's ``ingest_bindings`` block: each credential's enabled orgs as tenant ids.

    A credential binding an org the registry no longer holds is left out, so its
    records take ``default_org_id`` alone (:meth:`Tenancy.default_tenant_id`), never the
    org that is gone. So is a credential whose owning org is disabled, whose token no listener accepts. A
    disabled org is left out of every other binding, so no record lands in it. A credential
    naming an org whose file does not load is bound to ``unassigned``, which no org reads.
    One that signs Windows hosts in is left out instead, so the receiver refuses its hosts
    and they keep their events.

    A credential whose file does not load compiles to ``may_hold``, the tenant ids its
    stored entry may keep, which :func:`held_bindings` resolves.

    A relay credential carries ``relay`` in place of ``orgs`` (:meth:`Tenancy.relay_blocks`).
    One with no block is left out, and
    :func:`~dfe_engine.orgs.ingest_tokens.accepted_credentials` leaves its token out with it.

    Args:
        tenancy: The orgs and credentials to compile.

    Returns:
        ``{"credentials": {<id>: {"orgs": [...], "default_org": ...}}}``.
    """
    enabled = [org_tenant_ids(org) for org in tenancy.orgs if org.enabled]
    may_hold = sorted({UNASSIGNED_ORG_ID}.union(*enabled))
    credentials: dict[str, Any] = {
        name: {"may_hold": may_hold} for name in tenancy.unreadable_credentials
    }
    relays = tenancy.relay_blocks(unread=tenancy.unreadable_credentials)
    if not tenancy.relays_read:
        logger.warning(
            "relay credentials left out: the deployed dfe-receiver's config contract has no relay key",
            ingest_ids=sorted(c.name for c in tenancy.credentials if c.relay is not None),
        )
    for credential in sorted(tenancy.credentials, key=lambda c: c.name):
        if credential.relay is not None:
            if credential.name in relays:
                credentials[credential.name] = {"relay": relays[credential.name]}
            continue
        if tenancy.touches_unreadable(credential):
            if credential.wec is not None:
                continue
            credentials[credential.name] = _unassigned_binding()
            continue
        try:
            if not tenancy.org(credential.org).enabled:
                continue
            credentials[credential.name] = _binding(tenancy, credential)
        except UnknownOrgError as exc:
            logger.warning(
                "ingest credential left unbound: it names an org that is not registered",
                ingest_id=credential.name,
                org=str(exc),
            )
    return {"credentials": dict(sorted(credentials.items()))}


def held_bindings(compiled: Mapping[str, Any], stored: Any) -> dict[str, Any]:
    """*compiled*, each ``may_hold`` entry taking the *stored* one, narrowed to those tenant ids.

    A forward to a site left with no ``relay`` block goes. A block with nothing left goes
    too, and one that was ``may_hold`` is bound to ``unassigned`` in its place.
    """
    held = stored if isinstance(stored, dict) else {}
    bindings = {
        name: _kept_binding(held.get(name), entry["may_hold"]) if "may_hold" in entry else entry
        for name, entry in compiled.items()
    }
    while True:
        sites = {
            name: entry["relay"]
            for name, entry in bindings.items()
            if isinstance(entry.get("relay"), dict)
        }
        emptied = []
        for name, relay in sites.items():
            forwards = [site for site in relay.get("forwards") or [] if site in sites]
            bindings[name] = {"relay": {**relay, "forwards": forwards}}
            if not forwards and not relay.get("writes"):
                emptied.append(name)
        if not emptied:
            return bindings
        for name in emptied:
            if "may_hold" in compiled[name]:
                bindings[name] = _unassigned_binding()
            else:
                del bindings[name]


def _kept_binding(entry: Any, may_hold: Collection[str]) -> dict[str, Any]:
    """The stored *entry* with only the tenant ids in *may_hold*, else ``unassigned``."""
    if not isinstance(entry, dict):
        return _unassigned_binding()
    if isinstance(relay := entry.get("relay"), dict):
        writes, forwards = (
            value if isinstance(value := relay.get(key), list) else []
            for key in ("writes", "forwards")
        )
        kept = {
            "writes": [w for w in writes if isinstance(w, dict) and w.get("org") in may_hold],
            "forwards": [site for site in forwards if isinstance(site, str)],
        }
        return {**entry, "relay": {**relay, **kept}}
    stored = entry.get("orgs")
    orgs = [org for org in stored if org in may_hold] if isinstance(stored, list) else []
    if not orgs:
        return _unassigned_binding()
    default = entry.get("default_org")
    return {**entry, "orgs": orgs, "default_org": default if default in orgs else orgs[0]}


def _unassigned_binding() -> dict[str, Any]:
    return {"default_org": UNASSIGNED_ORG_ID, "orgs": [UNASSIGNED_ORG_ID]}
