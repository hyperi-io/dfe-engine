#  Project:      dfe-engine
#  File:         hunts/customers.py
#  Purpose:      The orgs a hunt reads, by name, and the tenant ids each resolved to
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A hunt's ``customers`` are org names, and its ``customer_tenant_ids`` what each resolved to.

The engine resolves each name through the org registry when it writes the hunt
(:func:`~dfe_engine.orgs.tenant_scope.tenant_ids_by_org`) and stores the result
beside the names, because the hunt runner reads the deploy repo and the registry
is not in it. Every org create, update and delete stores that org's tenant ids
afresh in each hunt naming it (:func:`with_org_tenant_ids`), and a deleted org's
entry goes. The runner refuses every fire of a hunt holding a customer with no
stored tenant ids, so its watermark waits for the hunt to be edited.
"""

from dataclasses import dataclass
from typing import Any

ORG_LISTS = "org_lists"
"""The hunt YAML key of a generated hunt's lists of orgs, which its rules name."""

CUSTOMER_TENANT_IDS = "customer_tenant_ids"
"""The hunt YAML key holding each customer's tenant ids, written by the engine."""


def hunt_customers(definition: dict[str, Any]) -> list[str]:
    """The org names a hunt reads: its ``customers``, each once.

    Args:
        definition: The parsed hunt YAML.

    Returns:
        The non-blank customer strings, stripped, in their given order. Empty when
        the hunt names none, or ``customers`` is not a list.
    """
    customers = definition.get("customers")
    if not isinstance(customers, list):
        return []
    named = [c.strip() for c in customers if isinstance(c, str) and c.strip()]
    return list(dict.fromkeys(named))


def customer_tenant_ids(definition: dict[str, Any]) -> dict[str, list[str]]:
    """Each customer's stored tenant ids, as the hunt runner reads them.

    Args:
        definition: The parsed hunt YAML.

    Returns:
        One entry per customer, in their given order, holding its non-blank stored
        ids stripped. Empty for a customer whose entry is missing, empty or not a list
        of strings, and an entry for an org the hunt does not name is left out.
    """
    stored = definition.get(CUSTOMER_TENANT_IDS)
    resolved = stored if isinstance(stored, dict) else {}
    held: dict[str, list[str]] = {}
    for customer in hunt_customers(definition):
        entry = resolved.get(customer)
        held[customer] = (
            [i.strip() for i in entry if isinstance(i, str) and i.strip()]
            if isinstance(entry, list)
            else []
        )
    return held


def hunt_tenant_ids(definition: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The ``_org_id`` values a hunt reads, and the customers with none stored.

    Args:
        definition: The parsed hunt YAML.

    Returns:
        The tenant ids of every resolved customer, sorted and each once, and the
        customers whose ``customer_tenant_ids`` entry is missing, empty or not a
        list of strings, in their given order.
    """
    tenant_ids: set[str] = set()
    unresolved: list[str] = []
    for customer, ids in customer_tenant_ids(definition).items():
        if ids:
            tenant_ids.update(ids)
        else:
            unresolved.append(customer)
    return sorted(tenant_ids), unresolved


@dataclass(frozen=True, slots=True)
class RuleOrgs:
    """The orgs one rule of a hunt reads, by the tenant ids the hunt holds.

    Attributes:
        listed: The tenant ids of the orgs the rule is for, sorted.
        held: Those of them it leaves out.
        unresolved: The orgs it is for that the hunt holds no tenant ids for.
    """

    listed: tuple[str, ...]
    held: frozenset[str]
    unresolved: tuple[str, ...]


def orgs_of(definition: dict[str, Any], entry: dict[str, Any]) -> RuleOrgs:
    """The orgs one rule of a hunt is for: the list it names, in a hunt that has lists.

    The rules of any other hunt are for all its customers.

    Args:
        definition: The parsed hunt YAML.
        entry: The hunt's entry for the rule. ``orgs`` names one of the hunt's
            ``org_lists``, and ``held`` has a key for each org the rule leaves out.

    Raises:
        ValueError: The entry names no list where the hunt has some, one the hunt doesn't
            have or one holding more than names, or ``held`` isn't a mapping.
    """
    ids = customer_tenant_ids(definition)
    orgs: Any = list(ids)
    name = entry.get("orgs")
    if name is not None or ORG_LISTS in definition:
        if name is None:
            raise ValueError("names no org list, so it is for no org")
        lists = definition.get(ORG_LISTS)
        orgs = lists.get(name) if isinstance(lists, dict) and isinstance(name, str) else None
        if not isinstance(orgs, list):
            raise ValueError(f"names the org list {name!r}, which the hunt doesn't have")
        if not all(isinstance(org, str) for org in orgs):
            raise ValueError(f"names the org list {name!r}, which holds a value that isn't text")
    held = entry.get("held")
    held = {} if held is None else held
    if not isinstance(held, dict):
        raise ValueError("has a 'held' that isn't a mapping of orgs")
    orgs = [org for org in orgs if isinstance(org, str)]
    listed = {tenant for org in orgs for tenant in ids.get(org, ())}
    return RuleOrgs(
        tuple(sorted(listed)),
        frozenset(tenant for org in held for tenant in ids.get(org, ())) & listed,
        tuple(sorted(org for org in orgs if org not in held and not ids.get(org))),
    )


def with_org_tenant_ids(
    definition: dict[str, Any], org: str, tenant_ids: list[str] | None
) -> dict[str, Any] | None:
    """The hunt with ``org``'s stored tenant ids set to ``tenant_ids``, or None if unchanged.

    Only ``org``'s entry moves, so a hunt naming several orgs keeps the others as
    stored. A hunt that does not name ``org`` is unchanged.

    Args:
        definition: The parsed hunt YAML.
        org: The org that was created, updated or deleted.
        tenant_ids: The org's tenant ids now
            (:func:`~dfe_engine.orgs.tenant_scope.org_tenant_ids`), or None for a
            deleted org, whose entry goes so the hunt fails as ``unknown_customers``
            rather than read the rows the org left behind.

    Returns:
        The hunt to store, or None when it does not name ``org`` or already holds
        exactly this.
    """
    if org not in hunt_customers(definition):
        return None
    stored = definition.get(CUSTOMER_TENANT_IDS)
    resolved = dict(stored) if isinstance(stored, dict) else {}
    if tenant_ids is None:
        if org not in resolved:
            return None
        del resolved[org]
    elif resolved.get(org) == tenant_ids:
        return None
    else:
        resolved[org] = list(tenant_ids)
    return {**definition, CUSTOMER_TENANT_IDS: resolved}
