#  Project:      dfe-engine
#  File:         outbound_tls.py
#  Purpose:      The TLS profile and named exception of each outbound connection
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The TLS posture of the engine's outbound connections.

Every connection runs on scalo's ``cnsa2`` profile. A public SaaS API takes ``public-rest``,
the exception the Rust apps name for the same peers. A peer an operator configures takes the
exception the operator sets for its connection in ``DFE_ENGINE_TLS_EXCEPTIONS``.
"""

import ssl
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from scalo.crypto import CryptoProfile, ExceptionAxis, TlsException, ssl_context

PUBLIC_REST = TlsException(
    "public-rest",
    "public REST APIs serve RSA or P-256 CA chains, and some accept only X25519 key exchange",
    signatures="public_pki",
    groups="x25519",
)

# GHCR answers a blob request with a redirect to this host.
GHCR_BLOB_ORIGIN = "https://pkg-containers.githubusercontent.com"

# Hosts an operator's forge and registry settings default to, which can't do cnsa2.
_PUBLIC_HOSTS = frozenset({"github.com", "api.github.com", "ghcr.io"})

# ClickHouse Cloud's certificate chain and key exchange are both outside cnsa2.
_PUBLIC_DOMAINS = (".clickhouse.cloud",)


@dataclass(frozen=True, slots=True)
class OutboundTls:
    """The profile of one outbound connection and the exception its peer needs.

    Attributes:
        profile: The scalo TLS profile.
        exception: What the peer needs beyond the profile, or None for a ``cnsa2`` peer.
    """

    profile: CryptoProfile = CryptoProfile.DEFAULT
    exception: TlsException | None = None

    def http_kwargs(self, *origins: str) -> dict[str, Any]:
        """Return the arguments scalo's ``HttpClient`` and ``AsyncHttpClient`` take for this posture.

        A client with an exception names the URLs it reaches, so the widened handshake
        goes to no other host. A ``cnsa2`` client is left unrestricted.

        Args:
            origins: The URLs the client reaches. Needed whenever the posture has an exception.

        Raises:
            ValueError: The posture has an exception and no origins were given.
        """
        kwargs: dict[str, Any] = {"crypto_profile": self.profile, "tls_exception": self.exception}
        if self.exception is not None:
            if not origins:
                raise ValueError(
                    f"tls exception `{self.exception.name}` needs the URLs the client reaches"
                )
            kwargs["origins"] = list(origins)
        return kwargs

    def context(
        self, *, cafile: str | None = None, connection: str | None = None
    ) -> ssl.SSLContext:
        """Return a client ``SSLContext`` for this posture.

        Args:
            cafile: A CA file to trust in place of the system store.
            connection: The peer, named in the exception's log line.

        Raises:
            ValueError: The exception doesn't resolve against the profile.
        """
        return ssl_context(
            self.profile, cafile=cafile, exception=self.exception, connection=connection
        )

    def for_url(self, url: str) -> OutboundTls:
        """Return this posture with ``public-rest`` where ``url`` is a public service's host.

        Args:
            url: The URL the connection is made to.
        """
        return self.for_host(urlsplit(url).hostname or "")

    def for_host(self, host: str) -> OutboundTls:
        """Return this posture with ``public-rest`` where ``host`` is a public service's.

        The public services are GitHub's git host, API and registry, and ClickHouse Cloud.
        An exception the operator set for the connection is kept, and so is a ``public-web``
        profile, which already takes what ``public-rest`` adds.

        Args:
            host: The host the connection is made to.
        """
        if self.exception is not None or self.profile is CryptoProfile.PUBLIC_WEB:
            return self
        host = host.lower()
        public = host in _PUBLIC_HOSTS or host.endswith(_PUBLIC_DOMAINS)
        return replace(self, exception=PUBLIC_REST) if public else self


def registry_origins(base_url: str) -> tuple[str, ...]:
    """Return the origins a registry client reaches: ``base_url``, and GHCR's blob host for GHCR.

    Args:
        base_url: The registry's base URL.
    """
    host = (urlsplit(base_url).hostname or "").lower()
    return (base_url, GHCR_BLOB_ORIGIN) if host == "ghcr.io" else (base_url,)


PUBLIC_SAAS = OutboundTls(exception=PUBLIC_REST)
"""A client of a fixed public SaaS API: an IdP's directory, Valhalla, ClickHouse Cloud."""


def exception_config(exception: TlsException) -> dict[str, Any]:
    """Return ``exception`` as the mapping a scalo ``tls.exception`` config key holds.

    Args:
        exception: The exception.
    """
    config: dict[str, Any] = {"name": exception.name, "reason": exception.reason}
    for axis in ExceptionAxis:
        names = exception.names(axis)
        if names:
            config[axis.value] = list(names)
    return config


def kafka_tls_section(exception: TlsException | None) -> dict[str, Any]:
    """Return the ``tls`` section of a scalo Kafka config, empty without an exception.

    An empty section leaves scalo to read ``kafka.tls`` from its own cascade.

    Args:
        exception: The exception set for the ``kafka`` connection, or None.
    """
    return {} if exception is None else {"exception": exception_config(exception)}
