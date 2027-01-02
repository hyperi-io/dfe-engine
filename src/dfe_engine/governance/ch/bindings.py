#  Project:      dfe-engine
#  File:         governance/ch/bindings.py
#  Purpose:      Derive group -> (tier, org) CH bindings from the RBAC group store
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Derive the CH bindings the reconciler renders group users from.

Groups already carry the org axis (``scope: org:<name>`` plus ``org_ids``), so
bindings are DERIVED rather than configured separately - one source of truth, and
an org-scoped group cannot drift from its ClickHouse user.

Platform roles win at system scope: a SYSTEM group holding a declared, unscoped
role other than the org viewer role reads UNRESTRICTED, even when a domain rule or
``org_ids`` tie it to an org. The org filter exists to fence tenants in, not to
fence the platform's own analysts out. A role marked ``scoped`` is a tenant role
wherever it is bound, and an org-scoped group's roles bind at that org's scope
only, so either gets its org's pinned user.

A group's org markers resolve to registered orgs by name or by tenant id, as the
HyperDX connection read and the sampler resolve them
(:func:`~dfe_engine.orgs.tenant_scope.resolve_orgs`). A group whose markers name
no registered org fails closed - it is skipped and gets no ClickHouse user at all,
because the alternative is an unrestricted user, and an unrestricted user reads
EVERY org's rows.

A group that claims no org and holds no platform role is skipped the same way:
nothing it holds reads across orgs, and it names no org to read. That covers a
roleless group, which every OIDC-synced group starts as, and one holding only
``org_viewer``, other ``scoped`` roles, or roles the definitions do not declare.
"""

import threading
from collections.abc import Collection, Mapping
from typing import Any

from scalo.logger import logger

from dfe_engine.auth.models import Scope, ScopedGrant, platform_grants
from dfe_engine.auth.roles import RoleConfig
from dfe_engine.orgs.tenant_scope import resolve_orgs

from .models import GroupChBinding, org_user_name

# Engine roles whose groups also read the otel database (every org's platform
# telemetry), held at system scope. Analysts and org-scoped groups never do.
OTEL_READER_ROLES = {"admin", "infra_admin"}

# The reconcile trigger derives after every org or group write and on each retry, so a
# standing misconfiguration is logged once per detail and again only after it clears.
_reported: dict[str, tuple[str, ...]] = {}
_reported_lock = threading.Lock()


def _report_problem(group: str, detail: tuple[str, ...]) -> bool:
    """Record a group's standing problem. Returns whether this detail is new for it."""
    with _reported_lock:
        if _reported.get(group) == detail:
            return False
        _reported[group] = detail
        return True


def _forget_resolved(problems: set[str]) -> None:
    """Drop the record of each group, deleted ones too, that has no problem in this run."""
    with _reported_lock:
        for name in _reported.keys() - problems:
            del _reported[name]


def _still_pinned(
    group: str,
    claimed: set[str],
    *,
    orgs: list[Any],
    broken: Collection[str],
    pins: Mapping[str, str],
) -> bool:
    """Whether the group's user is pinned to the one org its claims name.

    That is the one of ``orgs`` they resolve to, else one of ``broken`` that every claim could name.
    """
    pin = pins.get(GroupChBinding(group=group).user())
    if pin is None:
        return False
    ids = pin.split(",")
    if named := resolve_orgs(claimed, orgs):
        # Id by id, because one that two orgs declare resolves to neither.
        return len(named) == 1 and all(resolve_orgs([i], orgs) == named for i in ids)
    return any(pin == pins.get(org_user_name(org)) and claimed <= {org, *ids} for org in broken)


def derive_group_bindings(
    groups: list[Any],
    orgs: list[Any],
    *,
    role_config: RoleConfig | None = None,
    unreadable: frozenset[str] = frozenset(),
    broken: Collection[str] = (),
    pins: Mapping[str, str] | None = None,
    held: set[str] | None = None,
    report: bool = True,
) -> list[GroupChBinding]:
    """Map RBAC groups onto CH bindings, dropping any that cannot be expressed.

    ``groups`` are ``auth.groups.Group`` records and ``orgs`` the org registry's
    entries. A group's claimed orgs are its owning org (for ``org:``-scoped
    groups) plus its ``org_ids``, matching how ``api.deps`` resolves the same
    membership for an auth context. ``role_config`` is the role definitions
    ``authorize()`` reads, so a ``scoped`` role fences here as it does in the
    API. None reads the shipped ones.

    A group whose org can't be told while an org is ``unreadable`` gets no binding. It is
    added to ``held``, so its ClickHouse user is left as it is, when ``pins`` (the tenant
    ids each user is pinned to) shows that user still pinned to the one org its claims
    name, or to one of ``broken``, the orgs whose files don't load, where they name none.

    The tier is the group's ``ch_tier``, and an empty one resolves to the default
    analyst tier.

    A group that cannot be expressed, or holds platform roles beside org markers, is
    logged the first time, and again only when its detail changes or returns after
    it was fixed. ``report`` off logs nothing and leaves that record alone, for a read.
    """
    bindings: list[GroupChBinding] = []
    problems: set[str] = set()
    is_new = _report_problem if report else lambda _group, _detail: False

    for group in groups:
        scoped = {group.scope_org} if group.scope_org else set()
        claimed = scoped | set(group.org_ids)

        roles = set(getattr(group, "roles", []) or [])
        # Bound where api.deps binds them: the owning org's scope, else system-wide.
        grant_scope = Scope(type="org", id=group.scope_org) if group.scope_org else Scope()
        grants = [ScopedGrant(role=role, scope=grant_scope) for role in sorted(roles)]
        platform_roles = {grant.role for grant in platform_grants(grants, role_config=role_config)}
        if not claimed and not platform_roles:
            logger.debug(
                "group claims no org and holds no platform role; it gets no CH user",
                group=group.name,
            )
            continue

        if claimed and platform_roles:
            problems.add(group.name)
            if is_new(group.name, ("platform", *sorted(roles))):
                logger.info(
                    "group holds system-scope platform roles; its CH user is unrestricted "
                    "despite org markers",
                    group=group.name,
                    roles=sorted(roles),
                )
            claimed = set()

        # A claim naming nothing may be an unreadable org's, so the group is not
        # narrowed to the others it claims.
        if unreadable and not all(resolve_orgs([marker], orgs) for marker in claimed):
            problems.add(group.name)
            kept = _still_pinned(group.name, claimed, orgs=orgs, broken=broken, pins=pins or {})
            if kept and held is not None:
                held.add(group.name)
            outcome = "left as it is" if kept else "dropped"
            if is_new(group.name, ("unreadable", outcome, *sorted(claimed))):
                logger.error(
                    "group claims an org that can't be told while an org file does not load; "
                    f"any CH user it has is {outcome}",
                    group=group.name,
                    claimed=sorted(claimed),
                )
            continue

        resolved = {org.name for org in resolve_orgs(claimed, orgs)}
        if claimed and not resolved:
            problems.add(group.name)
            if is_new(group.name, ("unregistered", *sorted(claimed))):
                logger.error(
                    "group's org markers name no registered org; skipping its CH user",
                    group=group.name,
                    claimed=sorted(claimed),
                )
            continue

        if len(resolved) > 1:
            problems.add(group.name)
            if is_new(group.name, ("several", *sorted(resolved))):
                logger.error(
                    "group resolves to several orgs; skipping its CH user - "
                    "model the span as one org with many org_ids",
                    group=group.name,
                    orgs=sorted(resolved),
                )
            continue

        bindings.append(
            GroupChBinding(
                group=group.name,
                org=next(iter(resolved), ""),
                tier=getattr(group, "ch_tier", ""),
                ch_roles=["otel_reader"] if platform_roles & OTEL_READER_ROLES else [],
            )
        )

    if report:
        _forget_resolved(problems)
    return bindings
