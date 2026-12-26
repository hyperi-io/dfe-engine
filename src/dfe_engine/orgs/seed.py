#  Project:      dfe-engine
#  File:         orgs/seed.py
#  Purpose:      Create the organisations a deployment names in its settings
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Organisation seeding from settings.

A seeded org is created only when the registry does not hold it, so an org edited
in the console keeps its edits across restarts, and no org is ever deleted. The admin
and viewer groups an earlier org of a seeded name left are removed first, and the API
keys naming them lose them. The seed rewrites no hunt, so a hunt naming a seeded org keeps what it stored: one whose org
was deleted holds no ids for it and stays refused until it is edited.
"""

from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.auth.audit import audit_org_change
from dfe_engine.gitops.repo import GitopsRemoteError
from dfe_engine.orgs.role_groups import RoleGroupsLeftError, clear_earlier_org
from dfe_engine.orgs.tenant_scope import org_tenant_ids

if TYPE_CHECKING:
    from dfe_engine.auth.api_keys import APIKeyStore
    from dfe_engine.auth.groups import GroupStore
    from dfe_engine.orgs.registry import OrgRegistry
    from dfe_engine.settings import SeedOrg

SEED_ACTOR = "engine"


def seed_orgs(
    *,
    group_store: GroupStore,
    key_store: APIKeyStore,
    registry: OrgRegistry,
    seeds: list[SeedOrg],
    hunts: Any | None = None,
) -> list[str]:
    """Create each seed the registry lacks, unless a hunt reads one of its ids for another org.

    A seed whose earlier groups or keys cannot be removed is skipped with a warning.

    A hunt counts on main or on a review branch not yet merged, as on the org routes. A
    seed the forge cannot check within ``gitops.read`` is skipped with a warning, so a
    down forge never holds up startup, and the next boot seeds it.

    Args:
        group_store: Where the admin and viewer groups of each org are.
        key_store: Where the API keys are.
        registry: The org registry.
        seeds: ``orgs.seed_orgs``.
        hunts: The hunt registry, or None where the deployment carries none.

    Returns:
        The orgs created, in seed order.
    """
    created = []
    for seed in seeds:
        if registry.get(seed.name) is not None:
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
        try:
            clear_earlier_org(
                actor=SEED_ACTOR, group_store=group_store, key_store=key_store, org=seed.name
            )
        except RoleGroupsLeftError as exc:
            logger.warning(
                "organisation not seeded: what an earlier org of this name left could not "
                "be removed, so the next boot seeds it",
                org=seed.name,
                error=str(exc.__cause__ or exc),
            )
            continue
        registry.create(display_name=seed.display_name, name=seed.name, org_ids=seed.org_ids)
        audit_org_change(admin_id=SEED_ACTOR, change="created", org_name=seed.name)
        logger.info(f"Seeded organisation {seed.name!r}")
        created.append(seed.name)
    return created
