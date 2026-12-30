#  Project:      dfe-engine
#  File:         api/server.py
#  Purpose:      The uvicorn server dfe-engine run serves on
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The uvicorn server ``dfe-engine run`` serves on."""

import signal
import ssl
import sys
from collections.abc import Callable
from types import FrameType
from typing import Any, override

import uvicorn
from scalo.crypto import server_ssl_context

from dfe_engine.settings import ApiTlsSettings
from dfe_engine.startup_stop import exit_if_stopped, main_thread_waiting, record_stop

type SslContextFactory = Callable[[uvicorn.Config, Callable[[], ssl.SSLContext]], ssl.SSLContext]


def exit_on_sigterm() -> None:
    """Make SIGTERM end the process through Python's exit, which runs the exit flushes.

    uvicorn raises the signal again once it has shut down, under the action set before it started.
    """
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))


def server_config(
    app: Any,
    *,
    host: str,
    port: int,
    proxy_headers: bool = False,
    tls: ApiTlsSettings | None = None,
    metrics: Any | None = None,
) -> uvicorn.Config:
    """The uvicorn config every server on the engine image serves its app with.

    uvicorn's access line is off because it writes the request path, values and all.
    The engine app's ``AccessLogMiddleware`` writes the line with the route template
    instead.

    Args:
        app: The ASGI app to serve.
        host: The address to listen on.
        port: The port to listen on.
        proxy_headers: Let uvicorn read the client and scheme from a forwarding peer.
            Off for the engine API, whose app resolves them from
            ``api.forwarded_allow_ips`` itself.
        tls: The listener's TLS settings. HTTPS when they name a certificate and key,
            plain HTTP otherwise.
        metrics: The scalo ``MetricsManager`` that holds the listener's certificate
            expiry and reloads.

    Returns:
        The config, with uvicorn's loggers left on scalo's handlers.
    """
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        # None keeps uvicorn's loggers on scalo's handlers, which scrub tokens from its lines.
        log_config=None,
        access_log=False,
        proxy_headers=proxy_headers,
        ssl_context_factory=_tls_context_factory(tls, metrics) if tls is not None else None,
    )


def _tls_context_factory(tls: ApiTlsSettings, metrics: Any | None) -> SslContextFactory | None:
    """Return uvicorn's ``ssl_context_factory`` for ``tls``, or None when it names no certificate."""
    if not tls.enabled:
        return None

    def build(_config: uvicorn.Config, default: Callable[[], ssl.SSLContext]) -> ssl.SSLContext:
        return api_ssl_context(tls, metrics) or default()

    return build


def api_ssl_context(tls: ApiTlsSettings, metrics: Any | None = None) -> ssl.SSLContext | None:
    """Load the API listener's TLS context, or None when ``tls`` names no certificate.

    The context is scalo's server context on the settings' profile, so the listener
    offers that profile's TLS versions, suites and groups and nothing else.

    Args:
        tls: The listener's TLS settings.
        metrics: The scalo ``MetricsManager`` that holds the certificate's expiry and reloads.

    Raises:
        OSError: A certificate, key or CA file can't be read or doesn't load.
    """
    if not (tls.cert_file and tls.key_file):
        return None
    return server_ssl_context(
        tls.profile,
        cert_file=tls.cert_file,
        key_file=tls.key_file,
        ca_files=tls.ca_files,
        client_auth=tls.client_auth,
        connection="api",
        metrics=metrics,
    )


class DaemonServer(uvicorn.Server):
    """uvicorn's server, which a stop signal also ends while startup waits.

    uvicorn records a SIGTERM or SIGINT and acts on it once startup returns. One that
    lands inside a :func:`~dfe_engine.startup_stop.stoppable_wait` ends the process at
    once with status 128 plus the signal number, the status a shell gives a process
    that signal ended. One that lands in the schema pass ends it at the next object, once
    the schema lease is released. Anywhere else the stop waits for startup and drains as
    uvicorn's does.
    """

    # Called by uvicorn's signal capture, so vulture sees no caller.
    @override
    def handle_exit(self, sig: int, frame: FrameType | None) -> None:  # noqa: V105
        record_stop(sig)
        if not self.started and main_thread_waiting():
            exit_if_stopped()
        super().handle_exit(sig, frame)
