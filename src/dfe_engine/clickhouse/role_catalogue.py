#  Project:      dfe-engine
#  File:         clickhouse/role_catalogue.py
#  Purpose:      The ClickHouse role catalogue dfe-schemas ships, and the tenant setting it names
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The seed catalogue of ClickHouse tiers, roles and grants, read from the schema tree.

It imports neither :mod:`dfe_engine.governance` nor :mod:`dfe_engine.hunts`, which import
each other and both read it.
"""

from functools import lru_cache
from pathlib import Path
from typing import Any

from dfe_schemas.loader import load_version_entry

from dfe_engine.schema.plan import core_schemas_root
from dfe_engine.schema_cache import reseed_clears

CATALOGUE_REF = "roles/clickhouse"


@reseed_clears
@lru_cache(maxsize=8)
def _catalogue(root: Path) -> dict[str, Any]:
    return load_version_entry(root / f"{CATALOGUE_REF}.yaml", require_columns=False)


def catalogue() -> dict[str, Any]:
    """The ClickHouse role, tier and grant catalogue, from the tree the schema plan renders.

    Read it when it is needed, never into a module constant: boot re-seeds that tree after import.
    """
    return _catalogue(core_schemas_root())


def tenant_setting() -> str:
    """Custom setting carrying a user's tenant ids (comma-joined), pinned READONLY.

    The pin is the enforcement: a READONLY user setting rejects any override -
    including a ``SETTINGS`` clause inside attacker-authored query text - with
    SETTING_CONSTRAINT_VIOLATION (code 452). The server must allow the ``SQL_``
    custom-settings prefix (the clickhouse-cluster chart does).
    """
    return str(catalogue()["tenant"]["setting"])
