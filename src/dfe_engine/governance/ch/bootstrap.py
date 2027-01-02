#  Project:      dfe-engine
#  File:         governance/ch/bootstrap.py
#  Purpose:      Wire settings + the RBAC stores into a CH-RBAC reconcile
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The shared assembly between settings/stores and ``reconcile_ch_rbac``.

Every caller - app startup, the governance endpoint, and the trigger an org or
group change fires - needs the same admin client, secrets store, orgs and
bindings. Building them in one place keeps the callers from drifting apart.

Building the client stays a separate call so each caller keeps its own failure
policy: startup logs and continues, the endpoint returns 503, the trigger counts
the failure and retries after a back-off.

Imports are function-local because the rest of the ``governance.ch`` package is
pure rendering with no cluster or settings dependency.
"""

import os
import threading
from typing import Any

from dfe_engine.clickhouse.role_catalogue import catalogue

from .bindings import derive_group_bindings
from .models import ChServiceRole, default_service_roles
from .reconciler import (
    ChRbacReconciler,
    ReconcileResult,
    reconcile_ch_rbac,
    reconcile_ch_service_roles,
)

_ENABLED_VALUES = ("true", "1", "yes")

# Two runs minting the same new identity at once store one password and give
# ClickHouse the other, so the endpoint, startup and the change trigger take turns.
_RECONCILE_LOCK = threading.Lock()

TENANT_ISOLATION_ENV = "DFE_ENGINE_TENANT_ISOLATION_ENABLED"


def tenant_isolation_enabled() -> bool:
    """Whether to reconcile the CH tenant fence, defaulting to ON.

    The row policies this gates ARE the isolation, so a deployment that leaves it
    unset gets enforcement rather than `_org_id` columns nothing reads.
    """
    raw = os.environ.get(TENANT_ISOLATION_ENV, "").strip().lower()
    return raw in _ENABLED_VALUES if raw else True


def ch_admin_client(settings: Any) -> Any:
    """An admin ClickHouse client built from settings. Raises if unreachable."""
    from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager

    ch_cfg = {
        "ch_host": settings.clickhouse.host,
        "ch_port": settings.clickhouse.port,
        "ch_username": settings.clickhouse.username,
        "ch_password": settings.clickhouse.password,
        "ch_secure": settings.clickhouse.secure,
        "ch_ca_cert": settings.clickhouse.ca_cert,
    }
    return ClickHouseManager.get_instance(ch_cfg).get_clickhouse_client()._client


def reconcile_from_stores(
    admin_client: Any,
    *,
    settings: Any,
    org_registry: Any = None,
    group_store: Any = None,
    role_config: Any = None,
) -> ReconcileResult:
    """Reconcile CH RBAC from the org registry and the RBAC group store.

    A missing store contributes nothing rather than failing: an org registry with
    no groups still reconciles tiers, roles and row policies. ``role_config`` is
    the role definitions the group bindings read a role's ``scoped`` flag from;
    None reads the shipped ones. One run at a time in this process. A caller
    arriving mid-run waits for it.
    """
    from dfe_engine.secrets import build_secrets

    with _RECONCILE_LOCK:
        orgs, unreadable = (
            org_registry.snapshot() if org_registry is not None else ([], frozenset())
        )
        groups, broken_groups = (
            group_store.snapshot() if group_store is not None else ([], frozenset())
        )
        # Orgs that clash on a tenant id load, so their users are not held.
        broken_orgs = unreadable - (org_registry.clashing() if unreadable else frozenset())
        held_groups: set[str] = set(broken_groups)
        bindings = derive_group_bindings(
            groups,
            orgs,
            role_config=role_config,
            unreadable=unreadable,
            broken=broken_orgs,
            pins=ChRbacReconciler(admin_client).tenant_pins() if broken_orgs else None,
            held=held_groups,
        )
        return reconcile_ch_rbac(
            admin_client,
            secrets_store=build_secrets(settings.secrets),
            orgs=orgs,
            bindings=bindings,
            unreadable_orgs=sorted(unreadable),
            held_orgs=sorted(broken_orgs),
            held_groups=sorted(held_groups),
            service_roles=service_roles_for(settings),
            provided_passwords=provided_service_passwords(),
        )


def reconcile_service_roles_from_settings(admin_client: Any, *, settings: Any) -> ReconcileResult:
    """Reconcile the seeded service roles, their users and what a hunt rule runs under.

    Startup runs this in place of :func:`reconcile_from_stores` when tenant
    isolation is off. Shares the lock, because both mint the same identities.
    """
    from dfe_engine.secrets import build_secrets

    with _RECONCILE_LOCK:
        return reconcile_ch_service_roles(
            admin_client,
            secrets_store=build_secrets(settings.secrets),
            service_roles=service_roles_for(settings),
            provided_passwords=provided_service_passwords(),
        )


def service_roles_for(settings: Any) -> list[ChServiceRole]:
    """The seeded service roles, the view reader's profile carrying the ``query_views`` budgets.

    The views run as that reader, so its profile is the consumption envelope
    ``query_views.max_execution_time``, ``max_rows_to_read`` and
    ``max_memory_usage`` configure.
    """
    qv = settings.query_views
    budgets = {
        "max_execution_time": qv.max_execution_time,
        "max_rows_to_read": qv.max_rows_to_read,
        "max_memory_usage": qv.max_memory_usage,
    }
    reader = str(catalogue()["view_reader_role"])
    return [
        r.model_copy(update={"settings": _with_budgets(r.settings, budgets)})
        if r.role() == reader
        else r
        for r in default_service_roles()
    ]


def _with_budgets(profile: dict[str, Any], budgets: dict[str, int]) -> dict[str, Any]:
    """``profile`` with each budget as its setting's value, keeping the catalogue's constraint.

    A ceiling equal to the old value is a cap at the value, so it moves to the
    budget. Any other ceiling stays, raised to the budget where it is lower.
    """
    merged = dict(profile)
    for name, budget in budgets.items():
        setting = profile.get(name)
        if not isinstance(setting, dict):
            merged[name] = budget
            continue
        merged[name] = {**setting, "value": budget}
        if "max" in setting:
            pinned = setting["max"] == setting["value"]
            merged[name]["max"] = budget if pinned else max(setting["max"], budget)
    return merged


def provided_service_passwords() -> dict[str, str]:
    """Every seeded service role's deployment-provided password, keyed by role name."""
    from dfe_engine.settings import provided_service_password

    provided = {r.name: provided_service_password(r.name) for r in default_service_roles()}
    return {name: password for name, password in provided.items() if password}


def service_user_password(settings: Any, username: str) -> str:
    """The password a minted service user connects with, or "" when it has none yet.

    The deployment-provided password wins, as it does in the reconcile. Otherwise
    it is the secret the reconcile stored. A user that is not a minted service
    user has no password here.
    """
    from dfe_engine.secrets import build_secrets
    from dfe_engine.settings import provided_service_password

    role = next((r for r in default_service_roles() if r.mint_user and r.user() == username), None)
    if role is None:
        return ""
    if provided := provided_service_password(role.name):
        return provided
    return build_secrets(settings.secrets).get_or_none(role.secret_path()) or ""
