#  Project:      dfe-engine
#  File:         api/ch_identity.py
#  Purpose:      Which ClickHouse user a caller's request reads as, and that user's password
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The ClickHouse user behind a caller, for a route that reads as the caller."""

from dataclasses import dataclass, field
from typing import Any, NamedTuple

from fastapi import Request
from scalo.concurrency import run_blocking

from dfe_engine.api.deps import (
    groups_granting,
    held_orgs,
    live_role_config,
    reads_every_org,
    registered_orgs,
    secrets_store,
    unreadable_orgs,
)
from dfe_engine.auth import RoleConfig
from dfe_engine.auth.models import AuthContext, held_grants
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.governance.ch.bindings import derive_group_bindings
from dfe_engine.governance.ch.models import (
    ChTier,
    GroupChBinding,
    default_tiers,
    group_secret_path,
    role_name,
    tenant_pin,
    tenant_role,
)
from dfe_engine.orgs.tenant_scope import org_tenant_ids


@dataclass(frozen=True, slots=True)
class ConnectionIdentity:
    """The ClickHouse user a caller reads as, and the secret path of its password."""

    name: str
    username: str
    secret_path: str
    platform: bool = False


@dataclass(frozen=True, slots=True)
class GroupIdentity(ConnectionIdentity):
    """A group's ClickHouse user, and what ClickHouse must hold it to."""

    org: str = ""
    tier: str = ""
    roles: frozenset[str] = field(default_factory=frozenset)
    optional_roles: frozenset[str] = field(default_factory=frozenset)
    tenant_pin: str = ""

    def is_held(self, *, roles: frozenset[str], readonly: int, pin: str) -> bool:
        """Whether a session with these roles, ``readonly`` and tenant pin is held as it must be."""
        return (
            readonly in (1, 2)
            and self.roles <= roles <= self.roles | self.optional_roles
            and pin == self.tenant_pin
        )


class IdentityRefusal(NamedTuple):
    """Why a caller reads as no ClickHouse user."""

    code: str
    message: str


async def read_password(request: Request, identity: ConnectionIdentity) -> str:
    """The password the engine minted for *identity*, or ``""`` while it has none."""
    store = secrets_store(request)
    return await run_blocking(lambda: store.get_or_none(identity.secret_path)) or ""


def group_tiers() -> list[ChTier]:
    """The catalogue's tiers a group may hold, highest first."""
    return [tier for tier in default_tiers() if tier.read_only_refusal() is None]


def group_identity(request: Request, user: AuthContext) -> GroupIdentity | IdentityRefusal:
    """The ClickHouse user of the group that grants the caller ``query:direct``.

    Of several groups on one org, or all on the whole platform, the one with the highest
    tier counts. Blocking: it reads the group store and the org registry.

    Args:
        request: The request, for the stores and the role definitions.
        user: The caller's auth context.

    Returns:
        The identity, or the refusal to answer.
    """
    action = scopes_dict["query_direct"]
    config = live_role_config(request) or RoleConfig.load_builtin()
    store = getattr(request.app.state, "group_store", None)
    granting = {
        grant.role for grant in held_grants(user) if config.has_permission(grant.role, action)
    }
    stored = []
    if store is not None:
        found = [store.get(name) for name in groups_granting(user.groups, store)]
        stored = [group for group in found if group is not None]
    groups = [group for group in stored if granting.intersection(group.roles)]
    if not groups:
        return IdentityRefusal(
            "no_group",
            "Direct SQL runs as a group's ClickHouse user, and no group of this account grants "
            f"{action}: add the account to a group holding a role with it",
        )

    orgs = registered_orgs(request)
    bindings = derive_group_bindings(
        groups, orgs, role_config=config, unreadable=unreadable_orgs(request), report=False
    )
    every_org = reads_every_org(request, user, action)
    own = {org.name for org in held_orgs(request, user, action)}
    reached = [b for b in bindings if (b.org in own if b.org else every_org)]
    if len({binding.org for binding in reached}) != 1:
        covering = ", ".join(sorted(b.group for b in reached)) or "none"
        return IdentityRefusal(
            "no_single_org",
            f"The groups granting {action} must cover one org, or each the whole platform. "
            f"Groups that cover something: {covering}. Use an account or API key held to one org",
        )

    tiers = group_tiers()
    default = next((tier.name for tier in tiers if tier.default), "")
    rank = {tier.name: at for at, tier in enumerate(tiers)}
    usable = [b for b in reached if (b.tier or default) in rank]
    if not usable:
        return IdentityRefusal(
            "tier_not_allowed",
            f"Group '{reached[0].group}' holds ClickHouse tier '{reached[0].tier}', which direct "
            f"SQL can't use: set its ch_tier to one of {', '.join(rank)}",
        )
    chosen = min(usable, key=lambda b: (rank[b.tier or default], b.group))
    return _identity(chosen, tiers[rank[chosen.tier or default]], orgs)


def _identity(binding: GroupChBinding, tier: ChTier, orgs: list[Any]) -> GroupIdentity:
    org = next((org for org in orgs if org.name == binding.org), None)
    roles = {tier.role()} | ({tenant_role()} if org else set())
    if tier.has_client_key_quota():
        # Without it a session counts under the whole group's quota, not its person's.
        roles.add(tier.client_key_role())
    return GroupIdentity(
        name=binding.group,
        username=binding.user(),
        secret_path=group_secret_path(binding.group),
        platform=org is None,
        org=binding.org,
        tier=tier.name,
        roles=frozenset(roles),
        optional_roles=frozenset(role_name(name) for name in binding.ch_roles),
        tenant_pin=tenant_pin(org_tenant_ids(org)) if org else "",
    )
