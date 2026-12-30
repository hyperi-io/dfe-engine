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
from typing import Any, override

from scalo.cli.openapi import Invocation, ScaloHttpTransport, SpecCli, Store, Transport
from scalo.cli.openapi.layout import Layout
from scalo.cli.openapi.spec import Operation

from .authcmds import attach_builtins, read_password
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


def _optional_reauth_password(spec: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``spec`` whose ``auth reauth`` help says its password can be left out."""
    components = spec.get("components") or {}
    schemas = components.get("schemas") or {}
    body = schemas.get("ReauthRequest")
    if body is None:
        return spec
    password = {
        **body["properties"]["password"],
        "description": (
            "Your own password. Leave it out to be asked for it, or to send it as one line on "
            "stdin: given here, it shows in the process list and shell history."
        ),
    }
    body = {
        **body,
        "properties": {**body["properties"], "password": password},
        "required": [name for name in body["required"] if name != "password"],
    }
    return {**spec, "components": {**components, "schemas": {**schemas, "ReauthRequest": body}}}


class _EngineCli(SpecCli):
    """The generated tree, with ``auth reauth`` asking for a password it was not given."""

    @override
    def _execute(
        self, run: Invocation, operation: Operation, layout: Layout, values: dict[str, Any]
    ) -> None:
        # Each of these carries its own body, or sends none.
        whole = ("body", "cli_input_json", "cli_input_yaml", "generate_cli_skeleton")
        if (
            operation.command_path == ("auth", "reauth")
            and values["password"] is None
            and not any(values[name] for name in whole)
        ):
            values = {**values, "password": read_password(run)}
        super()._execute(run, operation, layout, values)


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
    cli = _EngineCli(
        _optional_reauth_password(
            _positional_path_params(spec if spec is not None else load_spec())
        ),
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
