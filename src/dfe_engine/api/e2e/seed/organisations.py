#  Project:      dfe-engine
#  File:         api/e2e/seed/organisations.py
#  Purpose:      Organisation seeder primitives for e2e-server
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Organisation seeding. Public methods are the scripts, and privates are reusable.

Each org write moves the hunts naming the org first, through the same calls the org
routes make, so a seeded org is never one its hunts read under stale tenant ids.
"""

from dfe_engine.api.e2e.seed.base import Seed
from dfe_engine.api.e2e.seed.sources import SEED_ACTOR
from dfe_engine.api.v1.orgs import refuse_held_tenant_ids, store_hunt_tenant_ids
from dfe_engine.orgs.bound_records import (
    OrgStores,
    clear_earlier_org,
    key_identifiers,
    revoke_org_keys,
)
from dfe_engine.orgs.ingest_credentials import BEARER_LISTENERS

_DEFAULT_ORGANISATION_NAME = "organisation"
_SEARCHABLE_COUNT = 50


def searchable_organisation_names() -> list[str]:
    """Org names ``seed_searchable_organisations`` writes."""
    return [f"searchable-org-{num}" for num in range(_SEARCHABLE_COUNT)]


class Organisations(Seed):
    """Create or reset organisations in the YAML org registry."""

    def seed_organisation(
        self,
        name: str = _DEFAULT_ORGANISATION_NAME,
        display_name: str = _DEFAULT_ORGANISATION_NAME,
    ) -> bool:
        """Seed a local organisation, named as yours while none is. Returns True when created, False when reset."""
        created = self._ensure_organisation(name, display_name=display_name)
        home = self._org_registry.home
        if (home is not None) and (home.get() is None):
            home.set(actor=SEED_ACTOR, name=name)
        return created

    def seed_searchable_organisations(self) -> bool:
        """Create fifty local organisations the list can search by name or label.

        Returns True when any were written, False when all fifty were already there.
        Each takes its own name as its only tenant id, so none shares a fence with
        your org or with ``seed_organisation``. A second call leaves an existing org
        as it is. ``reset_all`` removes them with every other org but yours.
        """
        changed = False
        for num, name in enumerate(searchable_organisation_names()):
            if self._org_registry.get(name) is not None:
                continue
            self._ensure_organisation(name, display_name=f"Searchable Organisation {num}")
            changed = True
        return changed

    def delete_all(self) -> None:
        """Clear every org but yours, and the hunts' ids for each.

        The ingest credentials go first, so no org is left bound by another's, and every
        ingest listener is opened again.
        """
        home_name = self._org_registry.home_name()
        credentials = self._org_registry.ingest_credentials
        for credential in credentials.list():
            # The token comes off the receiver before its record goes, as on an org delete.
            with self._org_registry.bearer_lock:
                self._org_registry.revoke_org(credential.org)
                credentials.delete(credential.name)
        self._org_registry.token_listeners.release(BEARER_LISTENERS, actor=SEED_ACTOR)
        for org in self._org_registry.list():
            if org.name == home_name:
                continue
            store_hunt_tenant_ids(self._hunt_registry, org.name, None, SEED_ACTOR)
            if self._api_key_store is not None:
                revoke_org_keys(
                    actor=SEED_ACTOR,
                    identifiers=key_identifiers(group_store=self._group_store, org=org.name),
                    key_store=self._api_key_store,
                    org=org.name,
                )
            self._org_registry.delete(org.name)

    def _ensure_organisation(self, name: str, *, display_name: str) -> bool:
        existing = self._org_registry.get(name)
        org_ids = list(existing.org_ids) if existing is not None else []
        if name not in org_ids:
            org_ids.append(name)
        refuse_held_tenant_ids(self._hunt_registry, name, org_ids)
        store_hunt_tenant_ids(self._hunt_registry, name, org_ids, SEED_ACTOR)
        if existing is None:
            stores = OrgStores(
                groups=self._group_store,
                keys=self._api_key_store,
                accounts=self._account_store,
                providers=self._oidc_registry,
                registry=self._org_registry,
                deploy_repo=self._gitcrud,
            )
            clear_earlier_org(actor=SEED_ACTOR, org=name, stores=stores)
            self._org_registry.create(name, org_ids=org_ids, display_name=display_name)
            return True
        self._org_registry.update(
            name,
            display_name=display_name,
            enabled=True,
            org_ids=org_ids,
        )
        return False
