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
client. Every one of them resolves its secure/verify/ca_cert kwargs through
:func:`resolve_clickhouse_tls` so a CA path applies identically everywhere, and
an unreadable CA file is refused up front rather than silently connecting
without a trust anchor.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ClickHouseCaCertUnreadable(RuntimeError):
    """DFE_ENGINE_CLICKHOUSE_CA_CERT names a file the process cannot open."""


@dataclass(frozen=True, slots=True)
class ClickHouseTls:
    """Resolved TLS posture for one clickhouse-connect client.

    The server certificate is always verified over HTTPS. ``secure`` off carries
    ``ca_cert=None`` inertly, so a caller that always applies
    :meth:`connect_kwargs` gets no behaviour change when secure is off.

    Attributes:
        secure: Whether the connection uses HTTPS.
        ca_cert: PEM CA file path trusted for verification, if any.
    """

    secure: bool
    ca_cert: str | None

    def connect_kwargs(self) -> dict[str, Any]:
        """The secure/verify/ca_cert kwargs for ``clickhouse_connect.get_client``.

        Returns:
            An empty dict when ``secure`` is off. Otherwise ``secure``, ``verify``
            (always True), and ``ca_cert`` (only when set).
        """
        if not self.secure:
            return {}
        # Stated rather than left to the driver's default, so no driver release can turn it off.
        kwargs: dict[str, Any] = {"secure": True, "verify": True}
        if self.ca_cert:
            kwargs["ca_cert"] = self.ca_cert
        return kwargs


def resolve_clickhouse_tls(*, secure: bool, ca_cert: str | None) -> ClickHouseTls:
    """Resolve one ClickHouse client's TLS posture.

    The single builder every clickhouse-connect call site in the engine goes
    through. A ``ca_cert`` path that does not exist or cannot be opened raises
    before any client is built, naming ``DFE_ENGINE_CLICKHOUSE_CA_CERT``, rather
    than clickhouse-connect silently connecting without a trust anchor.

    Args:
        secure: Whether the connection uses HTTPS.
        ca_cert: PEM CA file path, or None.

    Returns:
        The resolved TLS posture.

    Raises:
        ClickHouseCaCertUnreadable: ``ca_cert`` is set but cannot be opened.
    """
    if not secure:
        return ClickHouseTls(secure=False, ca_cert=None)
    if ca_cert is not None:
        _check_ca_cert_readable(ca_cert)
    return ClickHouseTls(secure=True, ca_cert=ca_cert)


def _check_ca_cert_readable(ca_cert: str) -> None:
    """Raise naming DFE_ENGINE_CLICKHOUSE_CA_CERT if ``ca_cert`` cannot be opened.

    Args:
        ca_cert: PEM CA file path to check.

    Raises:
        ClickHouseCaCertUnreadable: The file does not exist or cannot be read.
    """
    try:
        with Path(ca_cert).open("rb"):
            pass
    except OSError as exc:
        raise ClickHouseCaCertUnreadable(
            f"DFE_ENGINE_CLICKHOUSE_CA_CERT ({ca_cert}) could not be read: {exc}"
        ) from exc
