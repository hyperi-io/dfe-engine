#  Project:      dfe-engine
#  File:         orgs/lifecycle.py
#  Purpose:      Orchestrates org lifecycle across the registry and HyperDX
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Org lifecycle manager.

Orchestrates org creation and deletion across the OrgRegistry and HyperDXClient.
HyperDX operations are non-fatal - failures are logged as warnings and the org
operation proceeds.

ClickHouse isolation is NO LONGER a per-org database (the retired 2.1 model);
under the shared-table + ``_org_id`` model it is a per-org ROLE + restrictive row
policy, reconciled from the Org registry by
``governance.ch.ChRbacReconciler`` - not here.

Usage::

    from pathlib import Path
    from dfe_engine.orgs.lifecycle import OrgLifecycleManager
    from dfe_engine.orgs.registry import OrgRegistry

    registry = OrgRegistry(Path("/etc/dfe/orgs"))
    manager = OrgLifecycleManager(registry)
    org = await manager.create_org("acme", org_ids=["acme"], admin_id="admin")
"""

import functools
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.auth.audit import (
    audit_org_change,
    audit_org_hyperdx_failed,
    audit_org_hyperdx_provisioned,
)
from dfe_engine.delete_marks import MarkNotStoredError, SavedObjectsLeftError
from dfe_engine.orgs.bound_records import (
    OrgStores,
    clear_earlier_org,
    clear_org_objects,
    finish_claimed_deletes,
    finish_org_delete,
)
from dfe_engine.orgs.ingest_credentials import IngestListener, RecordNotChangedError
from dfe_engine.orgs.models import Org
from dfe_engine.orgs.registry import OrgIdsMovedError, OrgRegistry
from dfe_engine.orgs.role_groups import (
    drop_org_role_groups,
    ensure_org_role_groups,
    org_role_groups,
)
from dfe_engine.orgs.tenant_scope import org_tenant_ids

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from dfe_engine.hyperdx.client import HyperDXClient


ENGINE_ACTOR = "engine"


@dataclass(frozen=True, slots=True)
class FinishedDeletes:
    """What one run over the marked deletes left."""

    errors: list[str]
    """One line for each delete still unfinished."""


def _unfinished(*, exc: Exception, kind: str, name: str) -> str:
    """Log why a mark stays, and say whose."""
    logger.warning(
        "a clean-up is not finished", kind=kind, name=name, error=str(exc.__cause__ or exc)
    )
    return f"the clean-up of {kind} {name!r} is not finished; the engine log has the reason"


class OrgLifecycleManager:
    """Orchestrates org lifecycle across OrgRegistry and HyperDXClient.

    HyperDX operations are non-fatal: failures are logged and do not prevent the
    org operation from completing. Per-org ClickHouse isolation (row policies on
    ``_org_id``) is applied by ``governance.ch.ChRbacReconciler`` from the
    registry, not here - orgs share tables.
    """

    def __init__(
        self,
        registry: OrgRegistry,
        hyperdx_client: HyperDXClient | None = None,
        stores: OrgStores | None = None,
        on_providers_removed: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._registry = registry
        self._hdx = hyperdx_client
        self._stores = stores
        self._on_providers_removed = on_providers_removed
        # Creates and deletes take turns, so neither removes the other's groups.
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def create_org(
        self,
        name: str,
        *,
        org_ids: list[str] | None = None,
        display_name: str = "",
        admin_id: str,
    ) -> Org:
        """Create a new org and make sure the fork's default HyperDX team exists.

        Creates the org in the registry, then asks HyperDX for the shared default
        team (non-fatal). Per-org ClickHouse row-policy isolation is reconciled from
        the registry by the CH RBAC reconciler, not here.

        Args:
            name: Unique org name.
            org_ids: Tenant IDs for ClickHouse row-level security.
            display_name: Human-readable label.
            admin_id: Identity of the admin performing the operation.

        Returns:
            The newly created Org.

        Raises:
            ValueError: If an org with this name already exists.
            OrgRecordsLeftError: If groups an earlier org of this name left, or keys
                naming them, are still there, so nothing is created.
        """
        removed: list[str] = []
        try:
            # Off the event loop, since the write waits for any bearer secret sync under way.
            org = await run_blocking(
                functools.partial(
                    self._create,
                    name,
                    actor=admin_id,
                    org_ids=org_ids,
                    display_name=display_name,
                    removed=removed,
                )
            )
        finally:
            await self._stop_serving(removed)
        await self._provision_hyperdx(org)
        audit_org_change(admin_id=admin_id, org_name=name, change="created")
        return org

    async def delete_org(
        self, name: str, *, admin_id: str, held: frozenset[IngestListener] = frozenset()
    ) -> None:
        """Delete an org from the registry.

        The dfe-hyperdx fork exposes no team-deletion endpoint, so the shared
        default team is untouched. The CH RBAC reconciler drops the org's role
        + row policies on its next run.

        Args:
            name: Org to delete.
            admin_id: Identity of the admin performing the operation.
            held: Listeners the caller has confirmed closed.

        Raises:
            KeyError: If no org with *name* exists.
            ListenersNotStoredError: If a listener added since could not be closed.
            SecretsError: If its tokens could not be taken off the receiver.
            RecordNotChangedError: If the disk kept the org or one of its credentials.
            OrgRecordsLeftError: If the org is gone and what was bound to it is not.
        """
        org = self._registry.get(name)
        if org is None:
            raise KeyError(name)

        # Off the event loop, since a delete waits for any bearer secret sync under way.
        removed: list[str] = []
        try:
            await run_blocking(
                functools.partial(self._delete, name, admin_id=admin_id, held=held, removed=removed)
            )
        finally:
            await self._stop_serving(removed)

    async def claim(self, *, actor: str, markers: set[str]) -> None:
        """Finish each marked delete holding one of *markers*, for a write about to take them.

        Raises:
            OrgRecordsLeftError: Records bound to a deleted org may still be there.
            SavedObjectsLeftError: Its saved objects are still stored.
        """
        removed: list[str] = []
        try:
            await run_blocking(functools.partial(self._claim, actor, markers, removed))
        finally:
            await self._stop_serving(removed)

    def _claim(self, actor: str, markers: set[str], removed: list[str]) -> None:
        with self._lock:
            if self._stores is not None:
                finish_claimed_deletes(
                    actor=actor, markers=markers, removed_providers=removed, stores=self._stores
                )

    def finish_marked_deletes(self, *, removed: list[str]) -> FinishedDeletes:
        """Finish every delete of an org, group or account, and every dropped tenant id, still marked.

        Args:
            removed: Collects the sign-in providers deleted, for the caller to stop serving.

        """
        if self._stores is None:
            return FinishedDeletes(errors=[])
        stores = self._stores

        def finish_org(name: str) -> None:
            finish_org_delete(
                actor=ENGINE_ACTOR, org=name, removed_providers=removed, stores=stores
            )

        passes = [
            ("org", self._registry.deletes, finish_org),
            ("group", stores.groups.deletes, stores.groups.finish_delete),
        ]
        if stores.accounts is not None:
            passes.append(("account", stores.accounts.deletes, stores.accounts.finish_delete))
        unfinished = []
        for kind, marks, finish in passes:
            try:
                names = marks.names()
            except SavedObjectsLeftError as exc:
                logger.warning("delete marks not read", kind=kind, error=str(exc.__cause__ or exc))
                unfinished.append(
                    f"the {kind} delete marks can't be read; the engine log has the reason"
                )
                continue
            for name in names:
                try:
                    finish(name)
                except Exception as exc:  # one mark that can't be finished must not stop the rest
                    unfinished.append(_unfinished(kind=kind, name=name, exc=exc))
        return FinishedDeletes(errors=unfinished)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _create(
        self,
        name: str,
        *,
        actor: str,
        org_ids: list[str] | None,
        display_name: str,
        removed: list[str],
    ) -> Org:
        with self._lock:
            absent = self._registry.get(name) is None
            if absent:
                # Ahead of any write, since the create raises on the same files.
                self._registry.holder_of(name, org_ids)
            if absent and self._stores is not None:
                finish_claimed_deletes(
                    actor=actor,
                    markers={name, *(org_ids or [])},
                    removed_providers=removed,
                    stores=self._stores,
                )
            # Held from the look to the write, or another engine's new org of the name is cleared.
            with self._registry.bearer_lock:
                if self._stores is not None and self._registry.get(name) is None:
                    # An earlier org of this name may have left records the new one would take.
                    clear_earlier_org(
                        actor=actor, org=name, removed_providers=removed, stores=self._stores
                    )
                try:
                    # Ahead of the record, so a create that fails here can be sent again.
                    if self._stores is not None:
                        ensure_org_role_groups(group_store=self._stores.groups, org=name)
                    return self._registry.create(name, org_ids=org_ids, display_name=display_name)
                except Exception:
                    self._drop_groups_with_no_record(name)
                    raise

    def _delete(
        self,
        name: str,
        *,
        admin_id: str,
        held: frozenset[IngestListener],
        removed: list[str],
    ) -> None:
        with self._lock:
            org = self._registry.get(name)
            if org is None:
                raise KeyError(name)
            while True:
                tenant_ids = org_tenant_ids(org)
                try:
                    # Stored ahead of the record going, so a delete cut short is known after a restart.
                    with self._registry.deletes.marking(name, tenant_ids) as dropped:
                        self._delete_marked(
                            name,
                            admin_id=admin_id,
                            held=held,
                            read=org,
                            removed=removed,
                            tenant_ids=list(dict.fromkeys([*dropped, *tenant_ids])),
                            dropped=dropped,
                        )
                    return
                except MarkNotStoredError as exc:
                    raise RecordNotChangedError(f"Org '{name}' not removed") from exc
                except OrgIdsMovedError:
                    # Another engine's update landed, so its ids are marked too.
                    now = self._registry.get(name)
                    if now is None or now.created_at != org.created_at:
                        raise KeyError(name) from None
                    org = now

    def _delete_marked(
        self,
        name: str,
        *,
        admin_id: str,
        held: frozenset[IngestListener],
        read: Org,
        removed: list[str],
        tenant_ids: list[str],
        dropped: list[str],
    ) -> None:
        """Delete org *name* while its delete is marked, keeping the mark while anything is left.

        *dropped* is what an unfinished update had noted, which a refused delete leaves marked.
        """
        try:
            self._registry.delete(name, held=held, read=read)
        except Exception as exc:
            # A KeyError means the org read is gone, so a mark this call made covers nothing.
            if (isinstance(exc, KeyError) or self._registry.holds(name)) and not dropped:
                self._registry.deletes.remove(name)
            raise
        audit_org_change(admin_id=admin_id, org_name=name, change="deleted")
        passwords_gone = True
        # Once the org has gone, so a refused delete leaves them, and nothing made during it stays.
        if self._stores is not None:
            passwords_gone = clear_earlier_org(
                actor=admin_id,
                org=name,
                passwords_required=False,
                removed_providers=removed,
                stores=self._stores,
            )
            try:
                clear_org_objects(org=name, stores=self._stores, tenant_ids=tenant_ids)
            except SavedObjectsLeftError as exc:
                logger.warning(
                    "saved objects of a deleted org are still stored, for a reconcile to clear",
                    org=name,
                    error=str(exc.__cause__ or exc),
                )
                return
        # A password left behind keeps the mark, so no later org of the name is made over it.
        if passwords_gone:
            self._registry.deletes.remove(name)

    def _drop_groups_with_no_record(self, name: str) -> None:
        """Take back the groups a create made for an org it could not write."""
        if self._stores is None:
            return
        try:
            if self._registry.get(name) is None:
                groups = self._stores.groups
                made = [group for group in org_role_groups(org=name) if groups.holds(group)]
                drop_org_role_groups(group_store=groups, org=name)
                for group in made:
                    # Made by this create, so nothing was saved under it.
                    if not groups.holds(group):
                        groups.forget_delete(group)
        except Exception as exc:  # the create's own failure is the one to report
            logger.warning("org role groups left by a failed create", org=name, error=str(exc))

    async def _stop_serving(self, providers: list[str]) -> None:
        """Tell the sign-in routes that *providers* have gone."""
        if providers and self._on_providers_removed is not None:
            await self._on_providers_removed()

    async def _provision_hyperdx(self, org: Org) -> None:
        """Make sure the deployment's HyperDX team exists before the org is used.

        ``GET /team`` makes the fork create its default team. The engine calls it as
        its own machine identity, so the team is the deployment's, not the org's, and
        nothing is stored on the org. A user's team comes from their OIDC group.

        A team's ClickHouse connection is the fork's to create, from the material
        ``GET /api/v1/hyperdx/connection`` serves against the caller's own token.
        The engine writing one here hands every team the same credential and stops
        the fork provisioning the per-org one at all (dfe-engine#124, #312).

        Non-fatal: a failure is audited and the org is created regardless.

        Args:
            org: The org being created.
        """
        if self._hdx is None:
            return

        try:
            team = await self._hdx.get_team()
        except Exception as exc:
            audit_org_hyperdx_failed(org_name=org.name, exc=exc)
            return

        team_id = str(team.get("_id", "")) if team else ""
        if team_id:
            audit_org_hyperdx_provisioned(org_name=org.name, team_id=team_id)
            return

        audit_org_hyperdx_failed(org_name=org.name)
