#  Project:      dfe-engine
#  File:         orgs/seed.py
#  Purpose:      Create the organisations a deployment names in its settings
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Organisation seeding from settings.

A seeded org is created only when the registry does not hold it, so an org edited
in the console keeps its edits across restarts, and no org is ever deleted. A missing
org is written back with the members, accounts, keys and providers stored under its
name, and one warning counts them. Where an unfinished delete held its name or a tenant
id, the seed first removes what that delete left, and creates nothing while it can't.
The seed rewrites no hunt, so a hunt naming a seeded org keeps what it stored: one whose
org was deleted holds no ids for it and stays refused until it is edited.
"""

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.auth.audit import audit_org_change
from dfe_engine.delete_marks import SavedObjectsLeftError
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.orgs.bound_records import finish_claimed_deletes, key_identifiers
from dfe_engine.orgs.credential_lock import CredentialLockError
from dfe_engine.orgs.registry import UnreadableOrgError
from dfe_engine.orgs.role_groups import OrgRecordsLeftError, org_group_clash, org_role_groups
from dfe_engine.orgs.tenant_scope import org_tenant_ids

if TYPE_CHECKING:
    from dfe_engine.orgs.bound_records import OrgStores
    from dfe_engine.orgs.registry import OrgRegistry
    from dfe_engine.settings import SeedOrg

SEED_ACTOR = "engine"


def _name_clash(*, name: str, registry: OrgRegistry, stores: OrgStores) -> str | None:
    """How a stored org or group keeps *name* from being an org's, else None."""
    for org in registry.list():
        if org.name.lower() == name.lower():
            return f"differs only in case from that of the stored org '{org.name}'"
    return org_group_clash(group_store=stores.groups, org=name)


def _stored_under(*, name: str, registry: OrgRegistry, stores: OrgStores) -> dict[str, int]:
    """How many records bound to *name* are stored already, by kind."""
    found = (stores.groups.get(group) for group in org_role_groups(org=name))
    members = {
        member
        for group in found
        if group is not None and group.scope_org == name
        for member in group.members
    }
    identifiers = key_identifiers(group_store=stores.groups, org=name)
    accounts = [] if stores.accounts is None else stores.accounts.scan(skip_unreadable=True)
    keys = [] if stores.keys is None else stores.keys.readable()
    providers = [] if stores.providers is None else stores.providers.list()
    return {
        "members": len(members),
        "accounts": sum(
            a.org == name and not a.is_link_record and not a.is_soft_deleted for a in accounts
        ),
        "api_keys": sum(k.org == name or not identifiers.isdisjoint(k.groups) for k in keys),
        "providers": sum(provider.org == name for _, provider in providers),
        "ingest_credentials": sum(c.org == name for c in registry.ingest_credentials.list()),
    }


def _finish_deletes(*, registry: OrgRegistry, seed: SeedOrg, stores: OrgStores) -> bool:
    """Finish the deletes whose name or ids *seed* takes. False, with an error logged, where one can't be."""
    try:
        finish_claimed_deletes(
            actor=SEED_ACTOR,
            markers={seed.name, *org_tenant_ids(seed)},
            stores=replace(stores, registry=registry),
        )
    except (OrgRecordsLeftError, SavedObjectsLeftError) as exc:
        logger.error(
            "organisation not seeded: a delete is unfinished, and what it left can't be removed",
            org=seed.name,
            error=str(exc.__cause__ or exc),
        )
        return False
    return True


def seed_orgs(
    *,
    registry: OrgRegistry,
    seeds: list[SeedOrg],
    stores: OrgStores,
    hunts: Any | None = None,
) -> list[str]:
    """Create each seed the registry lacks, unless a hunt reads one of its ids for another org.

    A seed differing only in case from a stored org or group is skipped with an error.

    A hunt counts on main or on a review branch not yet merged, as on the org routes. A
    seed the forge cannot check within ``gitops.read`` is skipped with a warning, so a
    down forge never holds up startup, and the next boot seeds it.

    Args:
        registry: The org registry.
        seeds: ``orgs.seed_orgs``.
        stores: Where the records bound to each org are.
        hunts: The hunt registry, or None where the deployment carries none.

    Returns:
        The orgs created, in seed order.
    """
    created = []
    for seed in seeds:
        # Never written over: the registry has reported the file.
        if seed.name in registry.unreadable() or registry.get(seed.name) is not None:
            continue
        try:
            registry.holder_of(seed.name, org_tenant_ids(seed))
        except UnreadableOrgError as exc:
            logger.warning(
                "organisation not seeded: an org file that does not load may hold its name or "
                "a tenant id",
                org=seed.name,
                error=str(exc),
            )
            continue
        if (clash := _name_clash(name=seed.name, registry=registry, stores=stores)) is not None:
            logger.error(
                "organisation not seeded: its name clashes with a stored record",
                org=seed.name,
                clash=clash,
            )
            continue
        try:
            held = (
                hunts.tenant_id_holders(seed.name, org_tenant_ids(seed), bound="read")
                if hunts is not None
                else []
            )
        except GitopsRemoteError as exc:
            logger.warning(
                "organisation not seeded: the deploy repo could not be read to check its "
                "tenant ids, so the next boot seeds it",
                org=seed.name,
                error=str(exc),
            )
            continue
        if held:
            logger.warning(
                "organisation not seeded: a hunt still reads one of its tenant ids for another org",
                org=seed.name,
                hunts=sorted({h.hunt for h in held}),
            )
            continue
        if not _finish_deletes(registry=registry, seed=seed, stores=stores):
            continue
        kept = _stored_under(name=seed.name, registry=registry, stores=stores)
        try:
            registry.create(display_name=seed.display_name, name=seed.name, org_ids=seed.org_ids)
        # Another engine wrote it or one of its ids first or holds the write lock, a delete
        # is unfinished, or an org file stopped loading.
        except (
            CredentialLockError,
            SavedObjectsLeftError,
            UnreadableOrgError,
            ValueError,
        ) as exc:
            logger.warning("organisation not seeded", org=seed.name, error=str(exc))
            continue
        if any(kept.values()):
            logger.warning(
                "organisation seeded over records stored under its name, which it keeps",
                org=seed.name,
                **kept,
            )
        audit_org_change(admin_id=SEED_ACTOR, change="created", org_name=seed.name)
        logger.info(f"Seeded organisation {seed.name!r}")
        created.append(seed.name)
    return created
