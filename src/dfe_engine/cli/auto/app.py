#  Project:      dfe-engine
#  File:         cli/auto/app.py
#  Purpose:      Assemble the `dfe` CLI: scalo's SpecCli over the engine spec plus the engine-only commands
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Root of the ``dfe`` CLI.

scalo's ``SpecCli`` builds the command tree from the engine's OpenAPI document,
so an endpoint becomes a command with no CLI code. The commands with no
operation behind them are mounted on top: ``login``, ``config``, ``auth list``,
and the daemon-free ``local``, ``schema`` and ``kafka client-config``.
"""

import json
import os
import re
from pathlib import Path
from typing import Any

from scalo.cli.openapi import ScaloHttpTransport, SpecCli, Store, Transport

from .authcmds import attach_builtins
from .kafka import client_config
from .local import local_app
from .schema import schema_app

# The committed spec, in the source tree and in the image. An installed wheel has no copy.
SPEC_FILE = Path(__file__).parents[4] / "openapi" / "openapi.json"


def load_spec(path: Path = SPEC_FILE) -> dict[str, Any]:
    """The engine OpenAPI document, from the committed file or, where there is none, the in-process app factory.

    Building the app more than doubles a command's memory, and a command run in the engine's
    container shares the engine's limit.

    The CLI signs no tokens, but ``DFESettings`` refuses the production posture without a
    jwt_secret, which a schema Job does not carry. A throwaway one satisfies that check.
    """
    from dfe_engine.secrets import KEY_LENGTH, mint_value

    os.environ.setdefault("DFE_ENGINE_API_JWT_SECRET", mint_value(KEY_LENGTH))
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        from dfe_engine.api.app import create_app

        return create_app().openapi()


def _positional_path_params(spec: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``spec`` taking every path parameter as an argument, in path order, unless the operation names its own."""
    paths = {}
    for path, item in spec["paths"].items():
        names = re.findall(r"{([^}]+)}", path)
        paths[path] = {
            method: _with_positional(op, names)
            if names and isinstance(op, dict) and "x-scalo" in op
            else op
            for method, op in item.items()
        }
    return {**spec, "paths": paths}


def _with_positional(op: dict[str, Any], names: list[str]) -> dict[str, Any]:
    cli = op["x-scalo"].get("cli") or {}
    if cli.get("positional"):
        return op
    return {**op, "x-scalo": {**op["x-scalo"], "cli": {**cli, "positional": names}}}


def build_cli(
    spec: dict[str, Any] | None = None,
    *,
    transport: Transport | None = None,
    store: Store | None = None,
) -> SpecCli:
    """Build the ``dfe`` CLI.

    Args:
        spec: The OpenAPI document, the engine's own by default.
        transport: Sends the requests, ``scalo.http`` by default.
        store: Profiles and credentials, ``~/.config/dfe`` by default.

    Returns:
        The CLI, ready to ``main()``.
    """
    cli = SpecCli(
        _positional_path_params(spec if spec is not None else load_spec()),
        name="dfe",
        env_prefix="DFE_ENGINE",
        help="dfe - the Data Fusion Engine CLI. Command tree generated from the engine OpenAPI spec.",
        transport=transport or ScaloHttpTransport(),
        store=store,
    )
    attach_builtins(cli)
    cli.add_typer(local_app, "local")
    cli.add_typer(schema_app, "schema")
    cli.command("kafka", "client-config")(client_config)
    return cli
