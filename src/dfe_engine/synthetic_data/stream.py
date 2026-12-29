#  Project:      dfe-engine
#  File:         synthetic_data/stream.py
#  Purpose:      Live-tail cadence + delivery sinks for generated events
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Live-tail streaming of generated events.

Synthetic data is a demo/test stream, never a load generator: pacing is a Poisson
process at a modest configured rate (interarrival = expovariate draw), which
reads as live telemetry in a tail view - bursts and gaps, no metronome.

Sinks are tiny async callables. ``CollectSink`` gathers in memory (tests,
API responses). ``HttpPostSink`` posts JSON to dfe-receiver so a demo stream
exercises the real default data path end to end.
"""

import asyncio
import contextlib
import json
import time
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx2
from scalo.logger import logger

from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.synthetic_data.models import SyntheticDataError
from dfe_engine.synthetic_data.schema_source import SchemaEventFactory

# How long a batch the receiver refused waits before it is posted again.
_REFUSED_RETRY_SECONDS = 1.0


class EventSink(Protocol):
    """Anything that can accept generated events."""

    async def __call__(self, event: dict[str, Any]) -> None:
        """Deliver one event."""
        ...  # pragma: no cover - protocol signature

    async def flush(self) -> None:
        """Deliver anything buffered."""
        ...  # pragma: no cover - protocol signature


class CollectSink:
    """Collects events in memory - tests and count-bounded API calls."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def __call__(self, event: dict[str, Any]) -> None:
        """Keep the event."""
        self.events.append(event)

    async def flush(self) -> None:
        """Nothing buffered - present for the sink protocol."""


class HttpPostSink:
    """Posts events to an HTTP endpoint (dfe-receiver) in small batches.

    Args:
        url: Full ingest URL (e.g. ``https://receiver.example/ingest/syslog``).
        headers: Extra headers (auth token etc).
        batch_max: Events per POST (1 = one event per request).
        ndjson: Send batches as NDJSON lines instead of a JSON array.
        timeout: Per-request timeout seconds.
        refused_until: Epoch second until which a 401 is retried, while the receiver
            loads a token minted moments ago.
        tls: TLS posture of the connection to the receiver.
    """

    def __init__(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        batch_max: int = 10,
        ndjson: bool = False,
        timeout: float = 10.0,
        refused_until: float = 0.0,
        tls: OutboundTls = OutboundTls(),
    ) -> None:
        if batch_max < 1:
            raise SyntheticDataError("batch_max must be >= 1")
        self.url = url
        self.headers = headers or {}
        self.batch_max = batch_max
        self.ndjson = ndjson
        self.timeout = timeout
        self.refused_until = refused_until
        self._tls = tls
        self.sent = 0
        self.failed = 0
        self._buffer: list[dict[str, Any]] = []
        self._client: Any = None

    async def __call__(self, event: dict[str, Any]) -> None:
        """Buffer the event, and post the batch once it is full."""
        self._buffer.append(event)
        if len(self._buffer) >= self.batch_max:
            await self.flush()

    async def _get_client(self) -> Any:
        # One client for the sink's lifetime - a long demo stream must not
        # rebuild a connection pool per batch. retries=0 keeps degrade-fast
        # semantics: the scalo client would otherwise retry failed POSTs with
        # backoff, stalling the cadence and double-delivering on a late 5xx.
        if self._client is None:
            from scalo.http import AsyncHttpClient

            self._client = AsyncHttpClient(
                timeout=self.timeout, retries=0, **self._tls.http_kwargs(self.url)
            )
            await self._client.__aenter__()
        return self._client

    async def flush(self) -> None:
        """POST the buffered batch. Failures are counted, never fatal."""
        if not self._buffer:
            return
        batch, self._buffer = self._buffer, []
        try:
            while True:
                try:
                    await self._post(batch=batch)
                    break
                except httpx2.HTTPStatusError as exc:
                    wait = self.refused_until - time.time()
                    if (exc.response.status_code != 401) or (wait <= 0):
                        raise
                    await asyncio.sleep(min(wait, _REFUSED_RETRY_SECONDS))
            self.sent += len(batch)
        except Exception as exc:
            # A demo stream must degrade, not die: count it and stream on.
            self.failed += len(batch)
            logger.warning(
                "synthetic data POST failed", url=self.url, batch=len(batch), error=str(exc)
            )

    async def _post(self, *, batch: list[dict[str, Any]]) -> None:
        """POST one batch. The scalo client raises on a non-2xx answer."""
        client = await self._get_client()
        # The URL is passed whole: a base_url + "" join appends a trailing
        # slash and 404s on exact-path ingest routes.
        if self.ndjson:
            payload = "\n".join(json.dumps(e, default=str) for e in batch)
            headers = {**self.headers, "Content-Type": "application/x-ndjson"}
            await client.post(self.url, content=payload, headers=headers)
        else:
            body: Any = batch[0] if len(batch) == 1 else batch
            await client.post(self.url, json=body, headers=self.headers)

    async def aclose(self) -> None:
        """Release the HTTP client after the final flush."""
        if self._client is not None:
            client, self._client = self._client, None
            await client.__aexit__(None, None, None)


async def stream_events(
    factory: SchemaEventFactory,
    sink: EventSink,
    *,
    rate_eps: float = 5.0,
    count: int | None = None,
    duration_s: float | None = None,
) -> int:
    """Stream events at a live-tail cadence until a bound is reached.

    Args:
        factory: Event source.
        sink: Delivery target.
        rate_eps: Mean events per second (Poisson pacing). Rate ceilings are
            the service's job (``synthetic_data.max_rate_eps``).
        count: Stop after this many events.
        duration_s: Stop after this many seconds.

    Returns:
        Events emitted.

    Raises:
        SyntheticDataError: If neither ``count`` nor ``duration_s`` bounds the run,
            or the rate is not positive.
    """
    if count is None and duration_s is None:
        raise SyntheticDataError("stream needs a bound: count and/or duration_s")
    if rate_eps <= 0:
        raise SyntheticDataError("rate_eps must be positive")

    emitted = 0
    started = time.monotonic()
    rng = factory.pool.rng
    try:
        while True:
            if count is not None and emitted >= count:
                break
            if duration_s is not None and time.monotonic() - started >= duration_s:
                break
            await sink(factory.event(when=datetime.now(UTC)))
            emitted += 1
            delay = rng.expovariate(rate_eps)
            remaining = None
            if duration_s is not None:
                remaining = duration_s - (time.monotonic() - started)
                if remaining <= 0:
                    break
            await asyncio.sleep(min(delay, remaining) if remaining is not None else delay)
        await sink.flush()
    finally:
        # Cancellation must not leak the sink's HTTP client: shield the close
        # so a pending CancelledError cannot abort it mid-teardown.
        aclose = getattr(sink, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(BaseException):
                await asyncio.shield(aclose())
    logger.info(
        "synthetic data stream complete",
        events=emitted,
        seconds=round(time.monotonic() - started, 1),
        rate_eps=rate_eps,
    )
    return emitted
