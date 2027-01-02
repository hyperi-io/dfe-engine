#  Project:      dfe-engine
#  File:         cli/auto/kafka.py
#  Purpose:      `dfe kafka` - emit ready-to-use Kafka client config for a
#                provider so kcat / confluent / any librdkafka tool "just works".
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""``dfe kafka`` - Kafka provider tooling.

Headline command ``dfe kafka client-config``: connecting a CLI to Kafka is a
real PITA (bootstrap + security.protocol + sasl.mechanism + JAAS/creds all
have to line up per provider). This emits the correct librdkafka config for a
provider so you point a tool at it and it works:

    dfe kafka client-config --provider redpanda --tool kcat --out ~/.config/kcat.conf
    kcat -t dfe-events -C                 # just works

    # ephemeral, creds never land in a tracked file:
    eval "$(dfe kafka client-config --provider confluent-cloud --eval)"
    kcat -t dfe-events -C                 # just works (KCAT_CONFIG points at a 0600 temp file)

The emitted shape is the STANDARD librdkafka ``.properties`` file (bootstrap.servers
+ security.protocol + sasl.mechanisms + creds) that every librdkafka tool reads -
kcat via ``-F``/``$KCAT_CONFIG``, the confluent CLI, rpk, plain clients. The provider
DERIVES security.protocol + sasl.mechanism (SCRAM for owned/Redpanda/MSK, PLAIN for
Confluent Cloud). We never hand-set them. Creds come from the configured secrets
source (``.env`` / OpenBao via settings) unless passed explicitly.

The emitters live in ``scalo.kafka.toolconfig`` (one source of provider truth, many
tools). Creating and deleting a managed cluster is the deployment's job, not the
engine CLI's.

``dfe kafka topics`` is NOT here: topic CRUD is the governed engine surface
(``api/v1/kafka_topics.py``, dfe-engine#97), so it is generated from the spec
like every other API family and carries that surface's RBAC and audit. The
commands here are the local ones that reach no engine at all.
"""

import json
import os
import stat
import tempfile
from typing import Annotated, Literal

import typer
from scalo.kafka.toolconfig import Connection, emit_kafbat_cluster, emit_kcat


def _write_600(body: str, path: str) -> str:
    """Write ``body`` to ``path`` with 0600 perms (creds must not be world-readable)."""
    mode = stat.S_IRUSR | stat.S_IWUSR
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with open(fd, "w", encoding="utf-8") as fh:
        # A file that was already there keeps its own mode through os.open.
        os.fchmod(fd, mode)
        fh.write(body)
    return path


def client_config(
    provider: Annotated[
        str,
        typer.Option(
            help="Provider: strimzi / redpanda / redpanda-cloud / confluent-cloud / msk / plaintext."
        ),
    ],
    tool: Annotated[
        Literal["properties", "kcat", "kafbat"],
        typer.Option(
            help="Output shape: librdkafka .properties (default), kcat -F file (same), or kafbat-ui JSON."
        ),
    ] = "properties",
    bootstrap: Annotated[
        str | None, typer.Option(help="Bootstrap servers (else from settings/.env).")
    ] = None,
    username: Annotated[
        str | None, typer.Option(help="SASL username (else from settings/.env).")
    ] = None,
    password: Annotated[
        str | None, typer.Option(help="SASL password (else from settings/.env).")
    ] = None,
    schema_registry_url: Annotated[
        str | None, typer.Option(help="Schema registry URL (kafbat only).")
    ] = None,
    out: Annotated[
        str | None,
        typer.Option(metavar="FILE", help="Write to FILE (chmod 0600) instead of stdout."),
    ] = None,
    eval_: Annotated[
        bool,
        typer.Option(
            "--eval",
            help='Print `export KCAT_CONFIG=<0600 temp file>` for `eval "$(...)"` so kcat just works.',
        ),
    ] = False,
) -> None:
    """Emit ready-to-use client config for PROVIDER (kcat / confluent / librdkafka)."""
    from dfe_engine.settings import get_settings

    ks = get_settings().kafka
    bootstrap = bootstrap or ks.bootstrap_servers
    username = username if username is not None else ks.sasl_username
    password = password if password is not None else ks.sasl_password

    conn = Connection(
        bootstrap_servers=bootstrap,
        username=username or "",
        password=password or "",
        schema_registry_url=schema_registry_url or "",
    )

    kafbat = tool == "kafbat"
    if kafbat:
        # kafbat-ui cluster config (a dict) - JSON, for pasting into a clusters list.
        body = json.dumps(emit_kafbat_cluster(provider, conn), indent=2) + "\n"
    else:
        body = emit_kcat(provider, conn)  # kcat + properties are the same librdkafka body

    if eval_ and not kafbat:
        fd, path = tempfile.mkstemp(prefix="dfe-kafka-", suffix=".properties")
        os.close(fd)
        _write_600(body, path)
        # Eval-able: sets KCAT_CONFIG so a bare `kcat -t <topic>` reads this config.
        typer.echo(f"export KCAT_CONFIG={path}")
        typer.echo(f"# eval this, then: kcat -t <topic> -C   (config at {path}, 0600)", err=True)
        return

    if out:
        _write_600(body, out)
        use = "" if kafbat else f" Now: kcat -F {out} -t <topic> -C"
        typer.echo(f"wrote {out} (0600).{use}", err=True)
        return

    typer.echo(body, nl=False)
