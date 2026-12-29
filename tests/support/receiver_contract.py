#  Project:      dfe-engine
#  File:         tests/support/receiver_contract.py
#  Purpose:      Mount dfe-receiver and dfe-loader config contracts a test can change
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The emitted contracts of dfe-receiver, with or without ``relay``, and of dfe-loader."""

import json
from pathlib import Path
from typing import Literal

import pytest

from dfe_engine.appmgmt import contract

EMITTED = Path(__file__).parents[1] / "fixtures" / "contract" / "dfe-receiver"

_NAMES = {"type": "array", "items": {"type": "string"}, "default": []}
_WRITES = {
    "type": "object",
    "properties": {"org": {"type": "string", "default": ""}, "sources": _NAMES},
    "additionalProperties": False,
}
_RELAY = {
    "type": "object",
    "properties": {
        "writes": {"type": "array", "items": _WRITES, "default": []},
        "forwards": _NAMES,
    },
    "additionalProperties": False,
}
"""dfe-receiver's ``RelayBinding``, which the emitted fixture is older than."""

type Relay = Literal["read", "missing", "open", "broken", "unmounted"]


def mount_receiver(monkeypatch: pytest.MonkeyPatch, root: Path, relay: Relay) -> None:
    """Mount the receiver's schema under *root*, its ``relay`` key as *relay* says."""
    schema = json.loads((EMITTED / contract.SCHEMA_FILE).read_text(encoding="utf-8"))
    binding = schema["$defs"]["OrgBinding"]["properties"]
    binding.pop("relay", None)
    if relay == "open":
        # A binding that admits any key declares no ``relay`` of its own.
        schema["$defs"]["OrgBinding"]["additionalProperties"] = {}
    if relay == "read":
        binding["relay"] = {"anyOf": [_RELAY, {"type": "null"}], "default": None}
    text = "{" if relay == "broken" else json.dumps(schema)
    directory = root / relay / "dfe-receiver"
    directory.mkdir(parents=True, exist_ok=True)
    if relay != "unmounted":
        (directory / contract.SCHEMA_FILE).write_text(text, encoding="utf-8")
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(root / relay))


def mount_loader_with_no_queue(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Mount a dfe-loader contract whose own default leaves the dead letter queue off."""
    directory = root / "dfe-loader"
    directory.mkdir(parents=True, exist_ok=True)
    schema = json.loads((EMITTED.parent / "dfe-loader" / contract.SCHEMA_FILE).read_text("utf-8"))
    schema["properties"]["routing"]["default"]["dlq"]["enabled"] = False
    (directory / contract.SCHEMA_FILE).write_text(json.dumps(schema), encoding="utf-8")
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(root))
