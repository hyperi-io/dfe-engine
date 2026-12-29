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

from collections.abc import Callable
from dataclasses import dataclass, replace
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
    read: Callable[[], list[IngestCredential]],
) -> tuple[IngestCredential, ...]:
    """The credentials as they stood at one moment, which one pass over their files can miss."""
    seen = read()
    while (now := read()) != seen:
        seen = now
    return tuple(seen)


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
    """

    orgs: tuple[Org, ...] = ()
    credentials: tuple[IngestCredential, ...] = ()
    home: str | None = None
    token_listeners: frozenset[IngestListener] = frozenset()
    unreadable: frozenset[str] = frozenset()
    list_error: Exception | None = None
    relays_read: bool = True

    @classmethod
    def read(cls, registry: OrgRegistry) -> Tenancy:
        """The registry's orgs, ingest credentials, your org and closed listeners, as they are now.

        An unreadable your-org doc reads as none named, so the compile still runs and
        a record naming no org lands under ``unassigned`` until the doc is replaced. An
        unreadable listener doc reads as every listener needing a token.
        """
        try:
            home = registry.home_name()
        except ValueError as exc:
            logger.warning(
                "your organisation cannot be read, records naming no org land unassigned",
                error=str(exc),
            )
            home = None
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
        credentials = _settled(registry.ingest_credentials.list)
        relays_read = all(c.relay is None for c in credentials) or _deployed_reads_relay()
        return cls(
            orgs=tuple(orgs),
            unreadable=unreadable,
            credentials=credentials,
            relays_read=relays_read,
            home=home,
            token_listeners=closed,
            list_error=list_error,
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

    def relay_blocks(self) -> dict[str, dict[str, Any]]:
        """Each site's ``relay`` block, for the sites with something left to write.

        An org that is disabled or gone leaves ``writes``, and a site with no block leaves
        every other's ``forwards``. dfe-receiver refuses to start on a block with neither,
        or on a forward to a site it does not hold. Empty where it reads no ``relay``.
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


def _sets_signed_sites(name: str) -> bool:
    """Whether environment *name* sets dfe-fetcher's ``signed_files.sites``, or all around it."""
    from dfe_engine.appmgmt import contract

    setting = contract.env_setting("dfe-fetcher", name)
    return _at_signed_sites(setting)


def _env_sets_signed_sites(env: dict[str, Any]) -> bool:
    from dfe_engine.appmgmt import contract

    # By composed name, because a value can carry a second assignment.
    return any(_sets_signed_sites(name) for name in contract.compose_env(env))


def _at_signed_sites(setting: str) -> bool:
    return setting == "signed_files" or f"{setting}.".startswith("signed_files.sites.")


def writes_signed_sites(path: str, value: Any = None, *, roots: bool = True) -> bool:
    """Whether writing *value* at *path* of an overlay sets dfe-fetcher's ``signed_files.sites``.

    Args:
        path: The dot path written or removed.
        value: What is written there, None for a removal.
        roots: Whether writing a whole ``config`` or ``extraEnv`` always counts. Where False,
            only one whose *value* holds the setting does.
    """
    from dfe_engine.appmgmt import contract

    root, _, inner = path.partition(".")
    if root not in (contract.CONFIG_ROOT, "configOverrides", contract.ENV_ROOT):
        return False
    if not inner and roots:
        return True
    written = {inner: value} if inner else value
    if not isinstance(written, dict):
        return False
    if root == contract.ENV_ROOT:
        return _env_sets_signed_sites(written)
    return any(_at_signed_sites(str(key)) for key in written)


def logged_path(path: str, value: Any = None) -> str:
    """The path a commit, a review and the audit log give for a write of *value* at *path*.

    Every write that sets dfe-fetcher's ``signed_files.sites`` gives ``config``.
    """
    from dfe_engine.appmgmt import contract

    return contract.CONFIG_ROOT if writes_signed_sites(path, value, roots=False) else path


def without_relays(doc: Any) -> Any:
    """*doc* with every remote site left out.

    That is each ``ingest_bindings`` entry that carries ``relay``, and dfe-fetcher's
    ``signed_files.sites``, set by an environment name or not. A mapping that held
    nothing but those sites goes with them.
    """
    from dfe_engine.appmgmt import contract

    if not isinstance(doc, dict):
        return doc
    shown = {}
    for key, value in doc.items():
        if _sets_signed_sites(str(key)):
            continue
        kept = without_relays(value)
        if isinstance(kept, dict):
            if key == "signed_files":
                kept.pop("sites", None)
            elif key == contract.ENV_ROOT:
                kept = {n: v for n, v in kept.items() if not _env_sets_signed_sites({n: v})}
            if value and not kept:
                continue
        shown[key] = kept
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

    A relay credential carries ``relay`` in place of ``orgs`` (:meth:`Tenancy.relay_blocks`).
    One with no block is left out, and
    :func:`~dfe_engine.orgs.ingest_tokens.accepted_credentials` leaves its token out with it.

    Args:
        tenancy: The orgs and credentials to compile.

    Returns:
        ``{"credentials": {<id>: {"orgs": [...], "default_org": ...}}}``, ids sorted.
    """
    credentials: dict[str, Any] = {}
    relays = tenancy.relay_blocks()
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
            credentials[credential.name] = {
                "default_org": UNASSIGNED_ORG_ID,
                "orgs": [UNASSIGNED_ORG_ID],
            }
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
    return {"credentials": credentials}
