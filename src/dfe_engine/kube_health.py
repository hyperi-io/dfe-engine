#  Project:      dfe-engine
#  File:         kube_health.py
#  Purpose:      Whether the Kubernetes API answered the engine: a gauge and the uses left broken
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the engine reports when the Kubernetes API does not answer it.

The engine carries on without the API, so a broken connection otherwise shows only
in the log while a revoked ingest token stays accepted. Each use sets
``kubernetes_api_up`` to 1 or 0 on its last call, and a failing one is listed on
``GET /api/v1/system/status``. Readiness ignores it: a pod pulled from its Service
for one feature takes the console down.

The callers have no app in reach, so this state is per process. The engine binds its
metrics manager at app creation. With none bound, the gauge records nothing.
"""

import contextlib
import threading
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

API_UP = "kubernetes_api_up"

KubeUse = Literal["alert_destination_mirror", "argo_applications", "bearer_token_mirror"]
"""What the engine asks the Kubernetes API for.

- ``bearer_token_mirror``: the Secret the receiver reads its bearer tokens from.
- ``alert_destination_mirror``: the Secret the hunt runner reads destinations from.
- ``argo_applications``: the Argo CD Applications it refreshes and reads status from.
"""


class KubeMetrics:
    """The API gauge, or a no-op when no backend is wired.

    Args:
        manager: a scalo ``MetricsManager`` (anything exposing ``gauge``). ``None``
            means no backend, and every record method returns without doing anything.
    """

    def __init__(self, manager: Any | None = None) -> None:
        self._manager = manager
        if manager is None:
            return
        self._up = manager.gauge(
            API_UP, "1 when the last Kubernetes API call for this use worked, else 0", ["use"]
        )

    def up(self, use: KubeUse, *, worked: bool) -> None:
        """Record how the last call for *use* went."""
        if self._manager is None:
            return
        self._up.labels(use=use).set(int(worked))


@dataclass(frozen=True, slots=True)
class BrokenUse:
    """A use whose last Kubernetes API call failed.

    Attributes:
        use: What the call was for.
        error: The exception type behind it. Never its message, which can quote a Secret.
        since: RFC 3339 time of the first failure since a call for this use last worked.
    """

    use: KubeUse
    error: str
    since: str


class KubeHealth:
    """This process's failing Kubernetes API uses, one entry per use until it works."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._broken: dict[KubeUse, BrokenUse] = {}
        self._metrics = KubeMetrics()
        self._on_failed: Callable[[KubeUse], None] | None = None

    def bind(self, metrics: KubeMetrics) -> None:
        """Record later calls on *metrics*."""
        with self._lock:
            self._metrics = metrics

    def on_failed(self, listener: Callable[[KubeUse], None] | None) -> None:
        """Call *listener* after each later failed call, or nothing when None."""
        with self._lock:
            self._on_failed = listener

    def failed(self, use: KubeUse, error: Exception) -> None:
        """Record a failed call, and leave *use* broken."""
        with self._lock:
            self._metrics.up(use, worked=False)
            earlier = self._broken.get(use)
            since = earlier.since if earlier else datetime.now(UTC).isoformat()
            self._broken[use] = BrokenUse(use, type(error).__name__, since)
            listener = self._on_failed
        if listener is not None:
            listener(use)

    def worked(self, use: KubeUse) -> None:
        """Record a call that worked, which clears *use*."""
        with self._lock:
            self._metrics.up(use, worked=True)
            self._broken.pop(use, None)

    @contextlib.contextmanager
    def calling(self, use: KubeUse) -> Generator[None]:
        """Record the calls made inside, and let what they raise through."""
        try:
            yield
        except Exception as exc:
            self.failed(use, exc)
            raise
        self.worked(use)

    def broken(self) -> list[BrokenUse]:
        """Every failing use, sorted by use."""
        with self._lock:
            return sorted(self._broken.values(), key=lambda entry: entry.use)


_HEALTH = KubeHealth()


def kube_health() -> KubeHealth:
    """The process's view of the Kubernetes API, shared by every caller of it."""
    return _HEALTH


__all__ = [
    "API_UP",
    "BrokenUse",
    "KubeHealth",
    "KubeMetrics",
    "KubeUse",
    "kube_health",
]
