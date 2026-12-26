#  Project:      dfe-engine
#  File:         tests/support/meta_schemas.py
#  Purpose:      A meta schema for a test source that needs a table of its own
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A small meta schema, for a test whose temporary schemas folder holds none."""

from pathlib import Path

from dfe_engine.yaml_utils import yaml_dump


def write_meta_schema(*, schemas_dir: Path, name: str) -> str:
    """Write a meta schema with only the JSON column, and return the name a source gives it."""
    columns = [{"name": "_json", "type": "json", "expr": "@captured: raw_payload as JSON"}]
    version = {"date": "2026-01-01", "type": "model", "summary": name, "columns": columns}
    path = Path(schemas_dir) / "meta" / f"{name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    yaml_dump({"resource_type": "core", "current": "1.0.0", "versions": {"1.0.0": version}}, path)
    return f"meta/{name}"
