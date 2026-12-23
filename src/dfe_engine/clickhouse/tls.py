#  Project:      dfe-engine
#  File:         clickhouse/tls.py
#  Purpose:      Single TLS posture resolver for every clickhouse-connect client
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""One TLS setting, resolved once, for every clickhouse-connect client the engine mints.

``ClickHouseManager``, the restricted query client,
the hunt-runner CLI and the KEDA shim each build their own clickhouse-connect
client. Every one of them resolves its TLS through :func:`resolve_clickhouse_tls`,
so each handshakes on scalo's profile with the ``clickhouse`` connection's
exception, a CA path applies identically everywhere, and an unreadable CA file is
refused up front rather than silently connecting without a trust anchor.
"""

import functools
import os
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clickhouse_connect.driver import httputil
from urllib3 import PoolManager

from dfe_engine.outbound_tls import OutboundTls


class ClickHouseCaCertUnreadable(RuntimeError):
    """DFE_ENGINE_CLICKHOUSE_CA_CERT names a file the process cannot open."""


@dataclass(frozen=True, slots=True)
class ClickHouseTls:
    """Resolved TLS posture for one clickhouse-connect client.

    The server certificate is always verified over HTTPS. ``secure`` off carries
    ``ca_cert=None`` and no context inertly, so a caller that always applies
    :meth:`connect_kwargs` gets no behaviour change when secure is off.

    Attributes:
        secure: Whether the connection uses HTTPS.
        ca_cert: PEM CA file path trusted for verification, if any.
        context: The scalo client context every HTTPS connection takes, None when
            ``secure`` is off.
    """

    secure: bool
    ca_cert: str | None
    context: ssl.SSLContext | None = None

    def pool_manager(self, **options: Any) -> PoolManager:
        """Return a urllib3 pool whose HTTPS connections take :attr:`context`.

        clickhouse-connect builds its own pool on Python's default context unless it
        is handed one, so every client is handed this.

        Args:
            options: Further ``httputil.get_pool_manager`` options, such as ``maxsize``.
        """
        if self.context is not None:
            options["ssl_context"] = self.context
        # Stated rather than left to the driver's default, so no driver release can turn it off.
        return httputil.get_pool_manager(verify=True, **options)

    def connect_kwargs(self) -> dict[str, Any]:
        """The TLS kwargs for ``clickhouse_connect.get_client``.

        Every client of one context gets the same pool. clickhouse-connect never frees a
        pool it is handed, so a client rebuilt on reconnect must not mint a new one.

        Returns:
            An empty dict when ``secure`` is off. Otherwise ``secure``, ``verify``
            (always True) and ``pool_mgr``, the context's shared pool.
        """
        if not self.secure:
            return {}
        return {"secure": True, "verify": True, "pool_mgr": _shared_pool(self)}


def resolve_clickhouse_tls(
    *, secure: bool, ca_cert: str | None, host: str, outbound: OutboundTls
) -> ClickHouseTls:
    """Resolve one ClickHouse client's TLS posture.

    The single builder every clickhouse-connect call site in the engine goes
    through. A ``ca_cert`` path that does not exist or cannot be opened raises
    before any client is built, naming ``DFE_ENGINE_CLICKHOUSE_CA_CERT``, rather
    than clickhouse-connect silently connecting without a trust anchor. A
    ClickHouse Cloud host takes ``public-rest`` unless ``outbound`` names an
    exception.

    Args:
        secure: Whether the connection uses HTTPS.
        ca_cert: PEM CA file path, or None.
        host: The ClickHouse host.
        outbound: The ``clickhouse`` connection's profile and exception.

    Returns:
        The resolved TLS posture.

    Raises:
        ClickHouseCaCertUnreadable: ``ca_cert`` is set but cannot be opened.
        ValueError: The exception doesn't resolve against the profile, as any does
            under ``cnsa2-strict``.
    """
    if not secure:
        return ClickHouseTls(secure=False, ca_cert=None)
    stamp = _ca_cert_stamp(ca_cert) if ca_cert is not None else None
    context = _context(outbound.for_host(host), ca_cert, stamp)
    return ClickHouseTls(secure=True, ca_cert=ca_cert, context=context)


def release_pool(pool: PoolManager) -> None:
    """Close ``pool`` and drop it from clickhouse-connect's registry of pools.

    clickhouse-connect holds every pool it registers until process exit, and a client
    closes only a pool it built itself.

    Args:
        pool: A pool from :meth:`ClickHouseTls.pool_manager`.
    """
    pool.clear()
    httputil.all_managers.pop(pool, None)


@functools.lru_cache(maxsize=16)
def _shared_pool(tls: ClickHouseTls) -> PoolManager:
    """Return the one pool the clients of ``tls`` share, bounded as :func:`_context` is."""
    return tls.pool_manager()


@functools.lru_cache(maxsize=16)
def _context(
    outbound: OutboundTls, ca_cert: str | None, stamp: tuple[int, int] | None
) -> ssl.SSLContext:
    """Return one shared context per posture and CA file version.

    A reconnect loop resolves on every attempt, and each context holds its own trust
    store. ``stamp`` is part of the key so a rotated CA file gets a new context.
    """
    return outbound.context(cafile=ca_cert, connection="clickhouse")


def _ca_cert_stamp(ca_cert: str) -> tuple[int, int]:
    """Return the CA file's modification time and size, raising if it cannot be opened.

    Args:
        ca_cert: PEM CA file path to check.

    Raises:
        ClickHouseCaCertUnreadable: The file does not exist or cannot be read.
    """
    try:
        with Path(ca_cert).open("rb") as handle:
            status = os.fstat(handle.fileno())
            return status.st_mtime_ns, status.st_size
    except OSError as exc:
        raise ClickHouseCaCertUnreadable(
            f"DFE_ENGINE_CLICKHOUSE_CA_CERT ({ca_cert}) could not be read: {exc}"
        ) from exc
