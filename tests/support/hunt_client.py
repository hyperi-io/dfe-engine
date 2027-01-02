#  Project:      dfe-engine
#  File:         tests/support/hunt_client.py
#  Purpose:      A ClickHouse user that may run a rule's statement under the org row policies
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A user a hunt can run as, for a test that is not about the runner's own grants.

The suite's admin is a ``users.xml`` user, which ClickHouse cannot grant a role. The
user made here reads every org by default, as the runner does, and may take the rule
role. ``tests/integration/test_governance/test_hunt_runner_identity.py`` runs a hunt as
the user a deployment has, with nothing but its reconciled grants.
"""

import uuid
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from dfe_engine.governance.ch.models import hunt_rule_role
from dfe_engine.governance.ch.reconciler import fence_tables


@contextmanager
def hunt_user(admin: Any, params: dict[str, Any], database: str) -> Generator[dict[str, Any]]:
    """Fence *database* as a deploy does, and make a user that may run hunts over it.

    Args:
        admin: A client with admin rights on the server *params* names.
        params: The admin's connection.
        database: The data database. Its tables are fenced as they stand now.

    Yields:
        *params* with the new user's name and password.
    """
    fence_tables(admin, database=database)
    user, password = f"hunt_{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
    admin.command(f"CREATE USER {user} IDENTIFIED WITH sha256_password BY '{password}'")
    try:
        admin.command(f"GRANT CURRENT GRANTS ON *.* TO {user}")
        admin.command(f"GRANT `{hunt_rule_role()}` TO {user}")
        admin.command(f"ALTER USER {user} DEFAULT ROLE NONE")
        yield params | {"username": user, "password": password}
    finally:
        admin.command(f"DROP USER IF EXISTS {user}")
