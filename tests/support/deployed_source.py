#  Project:      dfe-engine
#  File:         tests/support/deployed_source.py
#  Purpose:      Leave a source as a deploy does, with no ClickHouse
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A source counts as deployed once main and this engine's own record both say so."""

from typing import Any

from dfe_engine.api.deps import _registries
from dfe_engine.source.deployment import SchemaDeployResult, SourceDeploymentStore


def mark_deployed(settings: Any, name: str, version: str = "1.0.0") -> None:
    """Record *name* deployed at *version*, on main and in this engine's deploy record."""
    source = _registries["source"].set_deployed_version(name, version, created_by="test")
    done = SchemaDeployResult(
        source_name=name, version=version, dry_run=False, applied=True, create_table=""
    )
    SourceDeploymentStore.from_settings(settings).save_deploy(done, source)
