#  Project:      dfe-engine
#  File:         hunts/org_fence.py
#  Purpose:      Run a rule's statement under ClickHouse's own org row policies
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The second layer holding a hunt to its orgs, enforced by ClickHouse.

A compiled statement names its orgs in its own WHERE. It also runs under
:func:`~dfe_engine.governance.ch.models.hunt_rule_role`, whose row policies return no
other org's row whatever the statement says. The role is active for a rule's own
statement alone: the runner's bookkeeping keeps its default role, which reads every row.

A direct ``query`` hunt is trusted SQL from the deploy repo and names no org, so it
does not run under the role.
"""

from collections.abc import Collection
from functools import lru_cache
from typing import Any

from dfe_engine.clickhouse.role_catalogue import tenant_setting
from dfe_engine.governance.ch.models import (
    HUNT_RUNNER,
    hunt_rule_role,
    service_user_name,
    tenant_pin,
)


def rule_settings(tenant_ids: Collection[str]) -> dict[str, str]:
    """The ClickHouse settings holding one rule statement to *tenant_ids* by row policy.

    ClickHouse refuses the statement when its user does not hold the role, and a read of
    a table the role is not granted, so a missing fence is a failed fire.

    Args:
        tenant_ids: The orgs the statement may read, by the tenant ids their rows carry.

    Returns:
        Settings to send with the statement, beside its own.

    Raises:
        ValueError: When *tenant_ids* is empty, or an id cannot be pinned.
    """
    return {"role": hunt_rule_role(), tenant_setting(): tenant_pin(tenant_ids)}


def require_rule_role(client: Any) -> None:
    """Raise ClickHouse's refusal unless *client*'s user may run a statement under the rule role."""
    client.query("SELECT 1", settings={"role": hunt_rule_role()})


@lru_cache(maxsize=2)
def _runner_manager(connection: tuple[tuple[str, Any], ...]) -> Any:
    """One pooled manager per connection, so a request does not open its own."""
    from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager

    return ClickHouseManager(dict(connection))


def rule_client(settings: Any) -> Any | None:
    """The engine's client connected as the hunt runner's user, or None while it has no password.

    The engine's own user reads every org and may be one ClickHouse cannot grant a role,
    so a preview or an on-demand run goes out as the user the hunt itself runs as.
    """
    from dfe_engine.governance.ch.bootstrap import service_user_password
    from dfe_engine.settings import get_clickhouse_config

    user = service_user_name(HUNT_RUNNER)
    password = service_user_password(settings, user)
    if not password:
        return None
    config = get_clickhouse_config(settings) | {"ch_username": user, "ch_password": password}
    return _runner_manager(tuple(sorted(config.items()))).get_clickhouse_client()
