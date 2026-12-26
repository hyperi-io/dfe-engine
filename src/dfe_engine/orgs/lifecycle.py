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
from typing import TYPE_CHECKING

from scalo.concurrency import run_blocking

from dfe_engine.auth.audit import (
    audit_org_change,
    audit_org_hyperdx_failed,
    audit_org_hyperdx_provisioned,
)
from dfe_engine.orgs.ingest_credentials import IngestListener
from dfe_engine.orgs.models import Org
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.orgs.role_groups import (
    clear_earlier_org,
    drop_org_role_groups,
    ensure_org_role_groups,
)

if TYPE_CHECKING:
    from dfe_engine.auth.api_keys import APIKeyStore
    from dfe_engine.auth.groups import GroupStore
    from dfe_engine.hyperdx.client import HyperDXClient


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
        group_store: GroupStore | None = None,
        key_store: APIKeyStore | None = None,
    ) -> None:
        self._registry = registry
        self._hdx = hyperdx_client
        self._groups = group_store
        self._keys = key_store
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
            RoleGroupsLeftError: If groups an earlier org of this name left, or keys
                naming them, are still there, so nothing is created.
        """
        # Off the event loop, since the write waits for any bearer secret sync under way.
        org = await run_blocking(
            functools.partial(
                self._create, name, actor=admin_id, org_ids=org_ids, display_name=display_name
            )
        )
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
            RoleGroupsLeftError: If the org is gone and its groups are not.
        """
        org = self._registry.get(name)
        if org is None:
            raise KeyError(name)

        # Off the event loop, since a delete waits for any bearer secret sync under way.
        await run_blocking(functools.partial(self._delete, name, admin_id=admin_id, held=held))

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _create(
        self, name: str, *, actor: str, org_ids: list[str] | None, display_name: str
    ) -> Org:
        with self._lock:
            if self._registry.get(name) is None and self._groups is not None:
                # An earlier org of this name may have left members in them, or keys naming them.
                clear_earlier_org(
                    actor=actor, group_store=self._groups, key_store=self._keys, org=name
                )
            # Ahead of the record, so a create that fails here can be sent again.
            if self._groups is not None:
                ensure_org_role_groups(group_store=self._groups, org=name)
            return self._registry.create(name, org_ids=org_ids, display_name=display_name)

    def _delete(self, name: str, *, admin_id: str, held: frozenset[IngestListener]) -> None:
        with self._lock:
            self._registry.delete(name, held=held)
            audit_org_change(admin_id=admin_id, org_name=name, change="deleted")
            # The groups go once the org has, so a refused delete leaves them and their members.
            self._drop_groups(name)

    def _drop_groups(self, name: str) -> None:
        """Raises: RoleGroupsLeftError: One of *name*'s two groups could not be removed."""
        if self._groups is not None:
            drop_org_role_groups(group_store=self._groups, org=name)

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
