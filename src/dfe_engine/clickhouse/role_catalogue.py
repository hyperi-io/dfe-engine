#  Project:      dfe-engine
#  File:         clickhouse/role_catalogue.py
#  Purpose:      The ClickHouse role catalogue dfe-schemas ships, and the tenant setting it names
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The seed catalogue of ClickHouse tiers, roles and grants, read from dfe-schemas.

It imports neither :mod:`dfe_engine.governance` nor :mod:`dfe_engine.hunts`, which import
each other and both read it.
"""

from functools import lru_cache
from typing import Any

from dfe_schemas import schemas_root
from dfe_schemas.loader import load_version_entry

CATALOGUE_REF = "roles/clickhouse"


@lru_cache(maxsize=1)
def catalogue() -> dict[str, Any]:
    """The ClickHouse role, tier and grant catalogue, as dfe-schemas declares it."""
    return load_version_entry(schemas_root() / f"{CATALOGUE_REF}.yaml", require_columns=False)


TENANT_SETTING = str(catalogue()["tenant"]["setting"])
"""Custom setting carrying a user's tenant ids (comma-joined), pinned READONLY.

The pin is the enforcement: a READONLY user setting rejects any override -
including a ``SETTINGS`` clause inside attacker-authored query text - with
SETTING_CONSTRAINT_VIOLATION (code 452). The server must allow the ``SQL_``
custom-settings prefix (the clickhouse-cluster chart does).
"""
