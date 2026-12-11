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

# Hosts an operator's forge and registry settings default to, which can't do cnsa2.
_PUBLIC_HOSTS = frozenset({"api.github.com", "ghcr.io"})


@dataclass(frozen=True, slots=True)
class OutboundTls:
    """The profile of one outbound connection and the exception its peer needs.

    Attributes:
        profile: The scalo TLS profile.
        exception: What the peer needs beyond the profile, or None for a ``cnsa2`` peer.
    """

    profile: CryptoProfile = CryptoProfile.DEFAULT
    exception: TlsException | None = None

    def http_kwargs(self) -> dict[str, Any]:
        """Return the arguments scalo's ``HttpClient`` and ``AsyncHttpClient`` take for this posture."""
        return {"crypto_profile": self.profile, "tls_exception": self.exception}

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
        """Return this posture with ``public-rest`` where ``url`` is GitHub's API or registry.

        An exception the operator set for the connection is kept, and so is a ``public-web``
        profile, which already takes what ``public-rest`` adds.

        Args:
            url: The URL the connection is made to.
        """
        if self.exception is not None or self.profile is CryptoProfile.PUBLIC_WEB:
            return self
        host = (urlsplit(url).hostname or "").lower()
        return replace(self, exception=PUBLIC_REST) if host in _PUBLIC_HOSTS else self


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
