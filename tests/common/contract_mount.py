#  Project:      dfe-engine
#  File:         tests/common/contract_mount.py
#  Purpose:      Write an app contract where the reader mounts it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A one-option contract written to a directory, for tests of what the catalogue says about it.

The option is a plain string in the schema, so the catalogue is the only thing that
constrains it or offers values for it.
"""

import json
from pathlib import Path
from typing import Any

from dfe_engine.appmgmt import contract

WIDGET_SCHEMA = {
    "type": "object",
    "properties": {
        "widget": {
            "type": "object",
            "properties": {"mode": {"type": "string"}},
        }
    },
}


def widget_field(**catalogue: Any) -> list[dict[str, Any]]:
    """A catalogue naming ``widget.mode``, with ``catalogue`` (``enum_values``, ...) on its field."""
    return [{"name": "widget", "fields": [{"name": "mode", **catalogue}]}]


def write_mount(root: Path, service: str, capabilities: list[dict[str, Any]]) -> Path:
    """Write ``WIDGET_SCHEMA`` and ``capabilities`` as ``service``'s contract under ``root``."""
    directory = root / service
    directory.mkdir(parents=True)
    (directory / contract.SCHEMA_FILE).write_text(json.dumps(WIDGET_SCHEMA))
    (directory / contract.CAPABILITIES_FILE).write_text(json.dumps(capabilities))
    return root
