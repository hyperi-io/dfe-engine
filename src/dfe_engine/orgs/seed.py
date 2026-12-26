#  Project:      dfe-engine
#  File:         orgs/seed.py
#  Purpose:      Create the organisations a deployment names in its settings
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Organisation seeding from settings.

A seeded org is created only when the registry does not hold it, so an org edited
in the console keeps its edits across restarts, and no org is ever deleted. What an
earlier org of a seeded name left is removed first, unless the whole organisations
folder was lost and the name's groups are still its own. The seed rewrites no hunt, so a hunt naming a seeded org keeps what it stored: one whose org
was deleted holds no ids for it and stays refused until it is edited.
"""

from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.auth.audit import audit_org_change
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.orgs.bound_records import clear_earlier_org
from dfe_engine.orgs.role_groups import OrgRecordsLeftError, org_group_twin, org_role_groups
from dfe_engine.orgs.tenant_scope import org_tenant_ids

if TYPE_CHECKING:
    from dfe_engine.orgs.bound_records import OrgStores
    from dfe_engine.orgs.registry import OrgRegistry
    from dfe_engine.settings import SeedOrg

SEED_ACTOR = "engine"


def _case_clash(*, name: str, registry: OrgRegistry, stores: OrgStores) -> str | None:
    """A stored org or group that differs from *name*'s only in case, else None."""
    for org in registry.list():
        if org.name.lower() == name.lower():
            return org.name
    return org_group_twin(group_store=stores.groups, org=name)


def _has_own_groups(*, name: str, stores: OrgStores) -> bool:
    """Whether a stored group of *name*'s two is tied to it."""
    found = (stores.groups.get(group) for group in org_role_groups(org=name))
    return any(group is not None and group.scope_org == name for group in found)


def seed_orgs(
    *,
    registry: OrgRegistry,
    seeds: list[SeedOrg],
    stores: OrgStores,
    hunts: Any | None = None,
) -> list[str]:
    """Create each seed the registry lacks, unless a hunt reads one of its ids for another org.

    A seed differing only in case from a stored org or group is skipped with an error, and
    one whose earlier records cannot be removed with a warning.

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
        if registry.get(seed.name) is not None:
            continue
        if (clash := _case_clash(name=seed.name, registry=registry, stores=stores)) is not None:
            logger.error(
                "organisation not seeded: its name differs only in case from a stored one",
                org=seed.name,
                stored=clash,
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
        if registry.held_nothing and _has_own_groups(name=seed.name, stores=stores):
            logger.warning(
                "the organisations folder was lost: seeding with the members, keys, accounts "
                "and providers stored under the name",
                org=seed.name,
            )
        else:
            try:
                clear_earlier_org(actor=SEED_ACTOR, org=seed.name, stores=stores)
            except OrgRecordsLeftError as exc:
                logger.warning(
                    "organisation not seeded: what an earlier org of this name left could "
                    "not be removed, so the next boot seeds it",
                    org=seed.name,
                    error=str(exc.__cause__ or exc),
                )
                continue
        registry.create(display_name=seed.display_name, name=seed.name, org_ids=seed.org_ids)
        audit_org_change(admin_id=SEED_ACTOR, change="created", org_name=seed.name)
        logger.info(f"Seeded organisation {seed.name!r}")
        created.append(seed.name)
    return created
