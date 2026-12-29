#  Project:      dfe-engine
#  File:         gitops/dulwich_transport.py
#  Purpose:      dulwich's HTTP(S) transport on a scalo TLS context, shared by every git caller
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""dulwich's HTTP(S) transport, built so the caller sets its TLS context and timeout.

``dulwich.porcelain`` takes no SSL context, and its fetch and ls-remote take no pool
manager or timeout either. These build the pool manager and the client the way
porcelain does, for the deploy repo and the rule feeds alike.
"""

import os
import ssl
from collections.abc import Callable
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..outbound_tls import OutboundTls

if TYPE_CHECKING:
    import urllib3
    from dulwich.client import FetchPackResult
    from dulwich.config import Config, StackedConfig
    from dulwich.repo import Repo

# Only the HTTP(S) client takes a pool manager.
HTTP_SCHEMES = ("http://", "https://")


def tls_context(url: str, tls: OutboundTls, *, connection: str) -> ssl.SSLContext | None:
    """Return the client context an HTTPS ``url`` handshakes on, or None for any other scheme.

    Args:
        url: The remote's URL.
        tls: The connection's profile and exception, before ``for_url``.
        connection: The peer, named in the exception's log line.
    """
    if urlsplit(url).scheme != "https":
        return None
    return tls.for_url(url).context(connection=connection)


def default_git_config() -> StackedConfig:
    """The config porcelain builds for a remote op that has no repo to read one from."""
    from dulwich.config import StackedConfig, env_config

    config = StackedConfig.default()
    env_override = env_config(os.environ)
    if env_override is not None:
        config.backends.insert(0, env_override)
    return config


def pool_manager(
    config: Config,
    *,
    base_url: str,
    context: ssl.SSLContext | None,
    timeout: float | None = None,
) -> urllib3.PoolManager:
    """Return dulwich's urllib3 manager, with every HTTPS pool it builds on ``context``.

    Args:
        config: The git config, for its ``http.*`` sections.
        base_url: The credential-free URL. It selects the ``http.*`` sections and the
            proxy bypass, neither of which wants the token.
        context: The TLS context, or None to keep urllib3's default.
        timeout: The connect and read timeout, or None for dulwich's default.
    """
    from dulwich.client import default_urllib3_manager

    manager = default_urllib3_manager(config, base_url=base_url, timeout=timeout)
    if context is not None:
        manager.connection_pool_kw["ssl_context"] = context
    # dulwich returns its auth wrapper only for auth callbacks, and none are passed here.
    return manager  # ty: ignore[invalid-explicit-return]


def as_path_bytes(host_path: str | bytes) -> bytes:
    """Dulwich's clients take the remote path as bytes, and the transport hands back either."""
    return host_path.encode() if isinstance(host_path, str) else host_path


def fetch_url(
    repo: Repo,
    url: str,
    pool: urllib3.PoolManager,
    progress: Callable[[bytes], None] | None = None,
) -> FetchPackResult:
    """Fetch from a URL remote into ``repo`` through ``pool``.

    This is ``porcelain.fetch``'s body for a URL remote, which imports no
    remote-tracking refs and needs no reflog entry.

    Args:
        repo: The open local repo.
        url: The remote's URL, credentials included.
        pool: The manager from :func:`pool_manager`.
        progress: dulwich's progress callback, or None.
    """
    from dulwich.client import get_transport_and_path

    client, host_path = get_transport_and_path(
        url, config=repo.get_config_stack(), pool_manager=pool
    )
    return client.fetch(as_path_bytes(host_path), repo, progress=progress)
