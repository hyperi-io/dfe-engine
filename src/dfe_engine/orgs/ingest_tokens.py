#  Project:      dfe-engine
#  File:         orgs/ingest_tokens.py
#  Purpose:      Mint ingest credential tokens and keep the receiver's bearer secrets in step
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Ingest credential tokens, minted through the engine's secrets interface.

Each credential's token is its own secret at ``ingest/credentials/<id>@<token_id>``,
with a new ``token_id`` for every mint, so a write never replaces or drops a token
another write stored. The receiver reads one secret per listener,
``ingest/bearer-tokens/<listener>``, holding
an ``<id>:<token>`` line for every live token that listener accepts, so the id in
front of the token names the binding the receiver holds the record to. The
per-listener secrets are derived: :func:`sync_bearer_tokens` rewrites them from the
credentials after every change, so a deleted credential's token, or a disabled org's,
stops working whichever writer made the change.

A listener authenticates from the first credential that lists it until an operator opens
it (:mod:`dfe_engine.orgs.token_listeners`). :func:`compile_listener_auth` compiles
``mode: bearer`` on that listener's secret then, so with no operator credential left
only the engine's own synthetic-data token gets in, on ``http``. A listener no credential ever listed runs ``mode: none``, under
which a record takes ``default_org_id``: your org's first tenant id, ``unassigned`` with
none named.

On Kubernetes the ``file`` backend writes under the engine's own volume, which no
receiver pod can mount. With ``DFE_ENGINE_INGEST_BEARER_SECRET`` set, :func:`sync_bearer_tokens`
also writes each listener's content into that Kubernetes Secret, keyed by listener, and
the receiver mounts it at :data:`RECEIVER_BEARER_MOUNT`. Every startup and every apps
reconcile syncs again, so a Secret recreated empty is refilled without a credential write.

No token is ever logged, and none is read back out of the API after the request
that mints it.
"""

import functools
import secrets as random_tokens
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, assert_never

from scalo.logger import logger
from scalo.secrets import SecretsManager

from dfe_engine.kube_health import kube_health
from dfe_engine.orgs.credential_lock import CredentialLockError
from dfe_engine.orgs.ingest_credentials import (
    BEARER_LISTENERS,
    SYNTHETIC_DATA_CREDENTIAL,
    IngestCredential,
    IngestListener,
)
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.secrets import DfeSecrets, SecretNameHeldError, mirror_put

if TYPE_CHECKING:
    from dfe_engine.orgs.registry import OrgRegistry
    from dfe_engine.settings import SecretsSettings

CREDENTIAL_SECRET_PREFIX = "ingest/credentials"
BEARER_SECRET_PREFIX = "ingest/bearer-tokens"

RECEIVER_BEARER_MOUNT = "/var/run/secrets/dfe/ingest-bearer-tokens"
"""Where dfe-receiver mounts the ``file`` backend's bearer tokens, read-only, one file per listener.

The ``file`` backend writes under the engine's own volume, so the receiver reads the
directory where the deployment mounts it rather than where the engine wrote it: the
backend's ``ingest/bearer-tokens`` directory on docker, the mirror Secret on Kubernetes.
"""

BEARER_REFRESH_SECONDS = 60
"""How often dfe-receiver re-reads a listener's bearer secret: a deleted, disabled or
rotated credential's token stops within this, plus a mounted Secret's kubelet sync."""

# 32 random bytes, URL-safe base64: no ':' and no line break, the receiver's two separators.
_TOKEN_BYTES = 32
# Hex, so a token id adds only characters every secrets backend takes in a name.
_TOKEN_ID_BYTES = 8


def credential_secret_path(credential: IngestCredential) -> str:
    """Where *credential*'s current token is stored: one secret per mint."""
    return f"{CREDENTIAL_SECRET_PREFIX}/{credential.name}@{credential.token_id}"


def bearer_secret_path(listener: str) -> str:
    """Where the receiver reads *listener*'s bearer token entries."""
    return f"{BEARER_SECRET_PREFIX}/{listener}"


def bearer_secret_source(listener: str, backend: SecretsSettings) -> str:
    """dfe-receiver's ``secret_source`` for *listener*'s bearer secret, where *backend* holds it.

    The spec names the secret as :class:`~dfe_engine.secrets.DfeSecrets` writes it: under
    the KV mount on OpenBao, under the name prefix on AWS Secrets Manager. A ``file``
    secret is named under :data:`RECEIVER_BEARER_MOUNT`. An ``aws:`` spec resolves only
    in a receiver built with scalo's ``secrets-aws``.
    """
    path = bearer_secret_path(listener)
    match backend.provider:
        case "openbao" | "vault":
            stored = f"{backend.mount}/{path}" if backend.mount else path
            return f"vault:{stored}:value"
        case "aws":
            return f"aws:{backend.name_prefix}/{path}"
        case "file":
            return f"file:{RECEIVER_BEARER_MOUNT}/{listener}"
        case _:
            assert_never(backend.provider)


def bearer_auth(listener: str, backend: SecretsSettings) -> dict[str, Any]:
    """*listener*'s dfe-receiver ``auth`` block in ``mode: bearer``, re-read every :data:`BEARER_REFRESH_SECONDS`."""
    return {
        "mode": "bearer",
        "bearer": {
            "secret_source": bearer_secret_source(listener, backend),
            "refresh_interval_secs": BEARER_REFRESH_SECONDS,
        },
    }


def compile_listener_auth(
    tenancy: Tenancy, backend: SecretsSettings
) -> dict[IngestListener, dict[str, Any]]:
    """Each bearer listener's dfe-receiver ``auth`` block.

    ``mode: bearer`` on the listener's secret while the listener needs a token
    (:func:`listeners_needing_token`), else ``mode: none``, under which the receiver lands
    a record under ``default_org_id``. :func:`sync_bearer_tokens` writes the secret from
    the accepted credentials, so a listener with none left holds no token and refuses every
    request. The receiver re-reads it every :data:`BEARER_REFRESH_SECONDS`.

    Args:
        tenancy: The orgs and credentials to compile.
        backend: The engine's secrets backend, which holds each listener's secret.

    Returns:
        The block by listener, every listener present.
    """
    closed = listeners_needing_token(tenancy)
    return {
        listener: bearer_auth(listener, backend) if listener in closed else {"mode": "none"}
        for listener in BEARER_LISTENERS
    }


def listing_credentials(tenancy: Tenancy, listener: IngestListener) -> list[IngestCredential]:
    """The accepted credentials that list *listener*, the engine's own left out."""
    return [
        credential
        for credential in accepted_credentials(tenancy)
        if credential.name != SYNTHETIC_DATA_CREDENTIAL and listener in credential.listeners
    ]


def _accepted_listed(tenancy: Tenancy) -> frozenset[IngestListener]:
    """The listeners an accepted credential lists."""
    return frozenset(
        listener for listener in BEARER_LISTENERS if listing_credentials(tenancy, listener)
    )


def unreadable_listed(tenancy: Tenancy) -> frozenset[IngestListener]:
    """The listeners listed by a credential naming an org whose file does not load."""
    return frozenset(
        listener
        for credential in tenancy.credentials
        if credential.name != SYNTHETIC_DATA_CREDENTIAL and tenancy.touches_unreadable(credential)
        for listener in credential.listeners
    )


def unreadable_orgs_listing(tenancy: Tenancy, listener: IngestListener) -> frozenset[str]:
    """The unreadable orgs named by a credential that lists *listener*, the engine's own left out."""
    named: set[str] = set()
    for credential in tenancy.credentials:
        if credential.name != SYNTHETIC_DATA_CREDENTIAL and listener in credential.listeners:
            named |= tenancy.unreadable & credential.named_orgs()
    return frozenset(named)


def listeners_needing_token(tenancy: Tenancy) -> frozenset[IngestListener]:
    """The listeners stored as closed, and those a credential lists.

    A credential whose token is refused only because an org file does not load still counts.
    """
    return tenancy.token_listeners | _accepted_listed(tenancy) | unreadable_listed(tenancy)


def listeners_left_closed(tenancy: Tenancy, credential: IngestCredential) -> list[IngestListener]:
    """The listeners of *credential* that need a token and that, without it, none lists."""
    closed = listeners_needing_token(tenancy)
    return [
        listener
        for listener in BEARER_LISTENERS
        if listener in credential.listeners
        and listener in closed
        and all(c.name == credential.name for c in listing_credentials(tenancy, listener))
    ]


def mint_token() -> str:
    """A new bearer token."""
    return random_tokens.token_urlsafe(_TOKEN_BYTES)


def new_token_id() -> str:
    """The ``token_id`` for a new mint, naming the secret its token is stored in."""
    return random_tokens.token_hex(_TOKEN_ID_BYTES)


def live_mints(credential: IngestCredential) -> list[IngestCredential]:
    """*credential* as it holds each of its live tokens alone, the newest first."""
    newest = credential.without_previous()
    if not credential.previous_token_id:
        return [newest]
    return [newest, newest.model_copy(update={"token_id": credential.previous_token_id})]


def store_token(secrets: DfeSecrets, credential: IngestCredential, token: str) -> None:
    """Store *token* as *credential*'s, under its ``token_id``."""
    secrets.put(credential_secret_path(credential), token)


def drop_token(secrets: DfeSecrets, credential: IngestCredential) -> None:
    """Remove each live token stored for *credential*, where one is.

    A later mint of the same id stores under another ``token_id``, so it is never dropped here.
    """
    if credential.wec is not None:
        return
    for minted in live_mints(credential):
        secrets.delete(credential_secret_path(minted))


def stored_token(secrets: DfeSecrets, credential: IngestCredential) -> str | None:
    """*credential*'s newest token, None where none is stored or it has been deleted."""
    try:
        return secrets.get_or_none(credential_secret_path(credential))
    except SecretNameHeldError:  # deleted, and held for the backend's recovery window
        return None


def bearer_entries(credentials: Iterable[IngestCredential], secrets: DfeSecrets) -> dict[str, str]:
    """Each listener's bearer secret content: one ``<id>:<token>`` line per live token.

    A credential whose token is not stored is left out and logged: it has nothing a
    sender could present.

    Args:
        credentials: Every ingest credential.
        secrets: The secrets interface holding the tokens.

    Returns:
        Content by listener, every listener present, lines sorted by id and ending
        in a newline so the secret is never empty.
    """
    lines: dict[str, list[str]] = {listener: [] for listener in BEARER_LISTENERS}
    for credential in sorted(credentials, key=lambda c: c.name):
        if credential.wec is not None:
            continue
        for minted in live_mints(credential):
            token = stored_token(secrets, minted)
            if token is None:
                logger.warning("ingest credential has no stored token", ingest_id=credential.name)
                continue
            for listener in credential.listeners:
                lines[listener].append(f"{credential.name}:{token}")
    return {
        listener: "".join(f"{line}\n" for line in found) or "\n"
        for listener, found in lines.items()
    }


def accepted_credentials(tenancy: Tenancy) -> list[IngestCredential]:
    """The credentials the receiver accepts: those whose owning org is registered and enabled.

    One naming an org whose file does not load is refused. So is a relay credential the
    bindings leave out, because the receiver lands an unbound token's records in the
    default org.
    """
    enabled = {org.name for org in tenancy.orgs if org.enabled}
    relays = tenancy.relay_blocks()
    return [
        c
        for c in tenancy.credentials
        if c.org in enabled
        and not tenancy.touches_unreadable(c)
        and (c.relay is None or c.name in relays)
    ]


def mirror_bearer_tokens(entries: dict[str, str], mirror: SecretsManager) -> list[str]:
    """Write each listener's content into the mirror Secret where the Secret holds something else.

    Compared with the Secret itself rather than the engine's backend, so a Secret reset
    or a write that failed earlier is caught up. A key is only ever written, never removed:
    the receiver keeps its last tokens when a file it reads disappears.

    Args:
        entries: Content by listener, as :func:`bearer_entries` builds it.
        mirror: The manager :func:`~dfe_engine.secrets.build_secret_mirror` returned.

    Returns:
        The listeners whose key was written.

    Raises:
        SecretsError: The Secret does not exist, the engine may not read or update it,
            or the API server could not be reached.
    """
    if not entries:
        return []
    with kube_health().calling("bearer_token_mirror"):
        written = [
            listener
            for listener, content in entries.items()
            if mirror_put(mirror, listener, content.encode("utf-8"))
        ]
    if written:
        logger.info("receiver bearer tokens written to the mirror Secret", listeners=written)
    return written


def _record_listed(registry: OrgRegistry) -> Tenancy:
    """The orgs to write tokens for, once any listed listener the stored list lacks is stored.

    A credential write stores those it adds. This catches an org enabled since, and a
    credential written while the deploy repo could not be. The orgs are read again after
    the store, so a write made while the deploy repo was waited on is kept. A list that
    cannot be written is logged.
    """
    tenancy = Tenancy.read(registry)
    # Not those of an unreadable org, which must be as they were once its file is fixed.
    missing = _accepted_listed(tenancy) - tenancy.token_listeners
    if not missing:
        return tenancy
    try:
        registry.token_listeners.require(missing)
    except Exception as exc:  # the bearer secrets must still be rewritten
        logger.warning(
            "ingest listeners not stored as needing a token",
            listeners=sorted(missing),
            error=str(exc),
        )
    return Tenancy.read(registry)


def sync_bearer_tokens(
    registry: OrgRegistry,
    secrets: DfeSecrets,
    mirror: SecretsManager | None = None,
    *,
    change: Callable[[Tenancy], Tenancy] | None = None,
) -> list[str]:
    """Rewrite each listener's bearer secret that no longer matches the accepted credentials.

    One sync runs at a time across every engine on the registry's directory, on
    ``registry.bearer_lock``, and no credential write lands while it runs.

    Args:
        registry: The org registry holding the credentials.
        secrets: The secrets interface.
        mirror: The mirror Secret's manager, None when no mirror is configured.
        change: What a write is about to do to the stored records, to take its tokens
            off before it lands.

    Returns:
        The listeners whose secret, or mirror Secret key, was rewritten.

    Raises:
        SecretsError: The backend or the mirror Secret refused, or another engine kept the
            lock. The backend is written first, so a refused mirror leaves it current and
            the next sync retries the mirror.
    """
    rewritten: set[str] = set()
    try:
        with registry.bearer_lock:
            tenancy = _record_listed(registry)
            if change is not None:
                tenancy = change(tenancy)
            entries = bearer_entries(accepted_credentials(tenancy), secrets)
            for listener, content in entries.items():
                path = bearer_secret_path(listener)
                if secrets.get_or_none(path) == content:
                    continue
                secrets.put(path, content)
                rewritten.add(listener)
            if mirror is not None:
                rewritten.update(mirror_bearer_tokens(entries, mirror))
    except CredentialLockError:
        # Nothing was synced, so a token replaced since may still be accepted.
        registry.leave(
            "bearer-sync", functools.partial(sync_bearer_tokens, registry, secrets, mirror)
        )
        raise
    return [listener for listener in BEARER_LISTENERS if listener in rewritten]


def resync_bearer_tokens(
    registry: OrgRegistry, secrets: DfeSecrets, mirror: SecretsManager | None
) -> bool:
    """Bring the bearer secrets back into step with no credential write behind it. Never raises.

    A failure is logged and left to the next startup, reconcile or credential write.

    Returns:
        Whether the secrets now match the accepted credentials.
    """
    try:
        rewritten = sync_bearer_tokens(registry, secrets, mirror)
    except Exception as exc:  # the write behind the caller has landed, so its answer stands
        logger.warning("receiver bearer tokens not brought back into step", error=str(exc))
        return False
    if rewritten:
        logger.info("receiver bearer tokens brought back into step", listeners=rewritten)
    return True
