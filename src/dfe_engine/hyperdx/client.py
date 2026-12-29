#  Project:      dfe-engine
#  File:         hyperdx/client.py
#  Purpose:      HyperDX control-API client shaped to the dfe-hyperdx fork's surface
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""HyperDX control-API client, shaped to the dfe-hyperdx fork's REAL surface.

The fork's control API is session-scoped: every call acts on the team of the
authenticated principal. The engine authenticates as its machine identity
(``svc:dfe-engine``), which the fork maps to the deployment's default team and
JIT-creates on first contact. There are NO ``/api/v1/teams`` routes and no team
create/delete endpoints. The surface this client reaches is::

    GET  /team                    the caller's team (JIT-creates the default team)
    POST /team/invitation         invite an email to the caller's team

A team's ClickHouse CONNECTION is deliberately absent: the fork creates exactly
one per team from the per-org material ``GET /api/v1/hyperdx/connection`` serves
against that user's own token, and an engine-written connection would hand every
team the same credential and stop the fork provisioning the per-org one
(dfe-engine#124).

The exceptions to session scope are the fork's ``/dfe/sources`` and ``/dfe/packs``
routes, which act on other teams than the caller's: the engine's own team has no
connection and no humans, so a DFE source written there reaches nobody.

All operations are **non-fatal**: if HyperDX is unreachable, failures are
logged as warnings and the caller proceeds normally. Only an unreachable fork
(no answer, or a 5xx) opens the client's circuit breaker. A request the fork
refuses with a 4xx fails that one call and nothing else.

Usage::

    from dfe_engine.hyperdx.client import HyperDXClient

    client = HyperDXClient(
        base_url="http://dfe-hyperdx:8000",
        token_provider=machine_token_source.token,
    )
    team = await client.get_team()
    written = await client.put_dfe_source("filebeat", spec)
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx2
from scalo.logger import logger
from scalo.resilience import CircuitBreaker, CircuitBreakerConfig, CircuitState

from dfe_engine.http_errors import describe_http_error
from dfe_engine.outbound_tls import OutboundTls

# This is a non-fatal side channel called inside interactive API requests
# (org create), so an unreachable fork must cost seconds, not the
# AsyncHttpClient default of 30s x 3 retries.
_TIMEOUT_SECONDS = 5.0
_RETRIES = 0
# A pack write touches every object on every team, and only a background pass makes one.
_BACKGROUND_TIMEOUT_SECONDS = 60.0
# After the fork proves unreachable the breaker re-probes once this window elapses,
# so a fork that boots after the engine recovers without an engine restart.
RETRY_AFTER_SECONDS = 60.0


def _is_unreachable(exc: BaseException) -> bool:
    """Whether a failed call says HyperDX is down: no answer at all, or a 5xx.

    A 4xx is the fork refusing this one request, so it says nothing about the next.
    """
    if isinstance(exc, httpx2.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, httpx2.TransportError)


def _refuses_connections(exc: BaseException) -> bool:
    """Whether nothing took the connection. One big write that fails says no more than that."""
    return isinstance(exc, (httpx2.ConnectError, httpx2.ConnectTimeout))


class HyperDXClient:
    """Manage the fork's session-scoped team and sources.

    All operations are non-fatal: if HyperDX is unreachable, log a
    warning and return gracefully.  Callers should not depend on success.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        token_provider: Callable[[], str] | None = None,
        tls: OutboundTls = OutboundTls(),
        ca_cert: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._tls = tls
        self._ca_cert = ca_cert
        self._api_key = api_key
        # Engine-minted machine JWT supplier. Wins over any static api_key.
        self._token_provider = token_provider
        # One unreachable answer is enough: the call already spent its timeout, and the
        # callers are interactive requests that cannot afford a second one.
        self._breaker = CircuitBreaker(
            "hyperdx",
            CircuitBreakerConfig(failure_threshold=1, reset_timeout=RETRY_AFTER_SECONDS),
        )

    # ------------------------------------------------------------------
    # Team (the fork exposes ONE team per authenticated principal)
    # ------------------------------------------------------------------

    async def get_team(self) -> dict[str, Any] | None:
        """Fetch the caller's team. The fork JIT-creates the default team here.

        Returns:
            Team dict (``_id``, ``name``, ``apiKey``, ...) or None on failure.
        """
        data = await self._request("get", "/team", op="get_team")
        return data if isinstance(data, dict) else None

    async def invite_member(self, email: str) -> bool:
        """Invite a user to the caller's team via ``POST /team/invitation``.

        Args:
            email: Email address to invite.

        Returns:
            True on success, False on failure (non-fatal).
        """
        data = await self._request(
            "post",
            "/team/invitation",
            json_body={"email": email},
            op="invite_member",
            email=email,
        )
        if data is None:
            return False
        logger.info("HyperDX member invited", email=email)
        return True

    # ------------------------------------------------------------------
    # Sources (fork SourceSchema: kind-discriminated union, passed through)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # DFE sources (the fork's cross-team fan-out, not the team-scoped surface)
    # ------------------------------------------------------------------

    async def put_dfe_source(self, name: str, spec: dict[str, Any]) -> dict[str, Any] | None:
        """Create or replace one DFE source on EVERY team, each over its own connection.

        Args:
            name: DFE source name. The HyperDX source carries the same name.
            spec: Source body without ``name`` or ``connection``.

        Returns:
            ``{"name", "written", "skipped"}`` by team name, or None on failure.
        """
        data = await self._request(
            "put",
            f"/dfe/sources/{name}",
            json_body=spec,
            op="put_dfe_source",
            source=name,
        )
        return data if isinstance(data, dict) else None

    async def delete_dfe_source(self, name: str) -> dict[str, Any] | None:
        """Remove one DFE source from every team holding it.

        Returns:
            ``{"name", "removed"}`` by team name, empty where the fork says for good
            that it holds no engine source of that name, or None on failure.
        """
        data = await self._request(
            "delete",
            f"/dfe/sources/{name}",
            op="delete_dfe_source",
            # 400 is a name its routes reject and 409 one that is not the engine's, so a repeat is refused too.
            nothing_held_on=(400, 409),
            source=name,
        )
        return data if isinstance(data, dict) else None

    async def list_dfe_sources(self) -> dict[str, Any] | None:
        """List every team and the DFE sources it holds, or None on failure."""
        data = await self._request("get", "/dfe/sources", op="list_dfe_sources")
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------------
    # Packs (the dashboards and saved searches of each, on the teams it is for)
    # ------------------------------------------------------------------

    async def list_packs(self) -> list[dict[str, Any]] | None:
        """List each pack HyperDX holds content of, or None on failure.

        A list with an entry that names no pack is a failure, since what it holds isn't known.
        """
        data = await self._request("get", "/dfe/packs", op="list_packs")
        packs = data.get("packs") if isinstance(data, dict) else None
        if not isinstance(packs, list):
            return None
        whole = all(isinstance(p, dict) and isinstance(p.get("name"), str) for p in packs)
        return packs if whole else None

    async def put_pack(self, name: str, body: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Bring the teams *body* names to its set, and take the pack off any other.

        Returns:
            Each object that could not be written, or None on failure.
        """
        return await self._change_pack("put", name, body)

    async def delete_pack(self, name: str) -> list[dict[str, Any]] | None:
        """Take a pack off every team, leaving each object a user edited.

        Returns:
            Each object that could not be removed, or None on failure.
        """
        return await self._change_pack("delete", name)

    async def _change_pack(
        self, method: str, name: str, body: dict[str, Any] | None = None
    ) -> list[dict[str, Any]] | None:
        data = await self._request(
            method,
            f"/dfe/packs/{name}",
            json_body=body,
            op=f"{method}_pack",
            timeout=_BACKGROUND_TIMEOUT_SECONDS,
            is_down=_refuses_connections,
            pack=name,
        )
        failed = data.get("failed") if isinstance(data, dict) else None
        if not isinstance(failed, list) or not all(isinstance(entry, dict) for entry in failed):
            return None
        return failed

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        op: str,
        nothing_held_on: tuple[int, ...] = (),
        timeout: float | None = None,
        is_down: Callable[[BaseException], bool] = _is_unreachable,
        **log_fields: object,
    ) -> Any | None:
        """One non-fatal HTTP round trip, or None when it fails.

        Only a failure that *is_down* reads as HyperDX being unreachable counts against
        the breaker. A 4xx, an unreadable body or a token the engine could not
        mint fails the one call and leaves the breaker closed. A status in
        ``nothing_held_on`` is logged and answered as an empty result, not None.
        """
        if not self._breaker.try_acquire_probe():
            logger.warning("HyperDX unreachable, skipping call", op=op, **log_fields)
            return None
        # Holding the single HALF_OPEN slot, which only a recorded result releases.
        probing = self._breaker.state is CircuitState.HALF_OPEN
        try:
            from scalo.http import AsyncHttpClient

            async with AsyncHttpClient(
                base_url=self._base_url,
                timeout=_TIMEOUT_SECONDS if timeout is None else timeout,
                retries=_RETRIES,
                cafile=self._ca_cert,
                **self._tls.http_kwargs(self._base_url),
            ) as client:
                verb = getattr(client, method)
                kwargs: dict[str, Any] = {"headers": self._headers()}
                if json_body is not None:
                    kwargs["json"] = json_body
                response = await verb(path, **kwargs)
                response.raise_for_status()
                # PUT/DELETE succeed with an empty body. Report success, not JSON.
                result = response.json() if response.content else {}
        except Exception as exc:
            if is_down(exc) or (probing and _is_unreachable(exc)):
                self._breaker.record_failure()
            elif not _is_unreachable(exc):
                self._breaker.record_success()
            # The exception text names the request URL, so the log carries the class and the status.
            logger.warning(
                "HyperDX call failed (non-fatal)", op=op, **describe_http_error(exc), **log_fields
            )
            if isinstance(exc, httpx2.HTTPStatusError):
                return {} if exc.response.status_code in nothing_held_on else None
            return None
        except BaseException:
            # A cancelled probe never reports, and a HALF_OPEN breaker rejects every call
            # until one does.
            if probing:
                self._breaker.record_failure()
            raise
        self._breaker.record_success()
        return result

    def _headers(self) -> dict[str, str]:
        """Return authorization headers for HyperDX API calls."""
        # Called per request, so a caching token_provider re-mints before expiry.
        bearer = self._token_provider() if self._token_provider else self._api_key
        return {
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        }
