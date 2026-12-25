#  Project:      dfe-engine
#  File:         api/metrics.py
#  Purpose:      What the API reports about mutating requests held for their turn
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The API's instruments, as scalo metrics.

A mutating request on the deploy-repo routers runs off the event loop but waits
its turn behind any other one in flight, so a write that queued is counted here,
on the metrics manager the engine serves on ``/metrics``. So is a request refused
because its account must change its password first, a password write refused
because the password is shorter than the floor, and a password check refused
unchecked because failed attempts made its caller wait. With no manager every
record call returns without doing anything, which is the state the unit suite runs in.
"""

from typing import Any

WRITES_HELD = "api_writes_held_total"
PASSWORD_CHANGE_REFUSALS = "api_password_change_refusals_total"  # noqa: S105, RUF100 - a metric name
PASSWORD_FLOOR_REFUSALS = "api_password_floor_refusals_total"  # noqa: S105, RUF100 - a metric name
SIGN_IN_THROTTLED = "api_sign_in_throttled_total"
BEARER_TOKENS_REFUSED = "api_bearer_tokens_refused_total"  # noqa: S105, RUF100 - a metric name
CLICKHOUSE_REACHABLE = "api_clickhouse_reachable"


class ApiMetrics:
    """The API's instruments, or a no-op set when no backend is wired.

    Args:
        manager: a scalo ``MetricsManager`` (anything exposing ``counter``). ``None``
            means no backend, and every record method returns without doing anything.
    """

    def __init__(self, manager: Any | None = None) -> None:
        self._manager = manager
        if manager is None:
            return
        self._held = manager.counter(
            WRITES_HELD, "Mutating requests that waited for another to finish", ["method"]
        )
        self._password_change = manager.counter(
            PASSWORD_CHANGE_REFUSALS,
            "Requests refused because the account must change its password first",
            ["method", "area"],
        )
        self._password_floor = manager.counter(
            PASSWORD_FLOOR_REFUSALS,
            "Password writes refused because the password is shorter than the floor",
            ["route"],
        )
        self._sign_in_throttled = manager.counter(
            SIGN_IN_THROTTLED,
            "Password checks refused unchecked because their username or address must wait",
            ["route"],
        )
        self._bearer_refused = manager.counter(
            BEARER_TOKENS_REFUSED,
            "Bearer tokens refused, by the verifier's error class, counted whatever the log shows",
            ["reason"],
        )
        self._clickhouse_reachable = manager.gauge(
            CLICKHOUSE_REACHABLE,
            "1 when the last readiness probe's ClickHouse ping answered, else 0",
        )

    @property
    def enabled(self) -> bool:
        """Whether a backend is wired, so a caller can skip work nothing reads."""
        return self._manager is not None

    def write_held(self, method: str) -> None:
        """Record a mutating request that found another one in flight."""
        if self._manager is None:
            return
        self._held.labels(method=method).inc()

    def password_change_refused(self, method: str, area: str) -> None:
        """Record a request refused until its account changes its password.

        Args:
            method: The HTTP method.
            area: The API area the route belongs to -- the first literal segment
                of the matched route, so the label is bounded by the route table.
        """
        if self._manager is None:
            return
        self._password_change.labels(method=method, area=area).inc()

    def password_floor_refused(self, route: str) -> None:
        """Record a password write refused because the password is under the floor.

        Args:
            route: The matched route template, so the label is bounded by the
                route table and never carries a path parameter's value.
        """
        if self._manager is None:
            return
        self._password_floor.labels(route=route).inc()

    def sign_in_throttled(self, route: str) -> None:
        """Record a password check refused before it ran, because its caller must wait.

        Args:
            route: The matched route template, so the label is bounded by the route table.
        """
        if self._manager is None:
            return
        self._sign_in_throttled.labels(route=route).inc()

    def clickhouse_reachable(self, up: bool) -> None:
        """Record what the readiness probe's ClickHouse ping said."""
        if self._manager is None:
            return
        self._clickhouse_reachable.set(1 if up else 0)

    def bearer_token_refused(self, reason: str) -> None:
        """Record a bearer token the verifier refused.

        Args:
            reason: The verifier's error class, such as ``ExpiredSignatureError``, so the
                label is bounded by the classes the library defines.
        """
        if self._manager is None:
            return
        self._bearer_refused.labels(reason=reason).inc()


__all__ = [
    "BEARER_TOKENS_REFUSED",
    "CLICKHOUSE_REACHABLE",
    "PASSWORD_CHANGE_REFUSALS",
    "PASSWORD_FLOOR_REFUSALS",
    "SIGN_IN_THROTTLED",
    "WRITES_HELD",
    "ApiMetrics",
]
