#  Project:      dfe-engine
#  File:         tests/unit/test_synthetic_data/test_stream.py
#  Purpose:      Cadence bounds, sink behaviour, degrade-not-die delivery
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

from typing import Any

import pytest

from dfe_engine.source.models import SchemaColumn
from dfe_engine.synthetic_data.models import SyntheticDataError
from dfe_engine.synthetic_data.schema_source import SchemaEventFactory
from dfe_engine.synthetic_data.stream import HttpPostSink, stream_events


def make_factory(seed: int = 1) -> SchemaEventFactory:
    columns = [
        SchemaColumn(name="hostname", type="string", expr="@source: host"),
        SchemaColumn(name="message", type="text", expr="@source: message"),
    ]
    return SchemaEventFactory(columns, seed=seed)


class CollectSink:
    """Collects events in memory."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def __call__(self, event: dict[str, Any]) -> None:
        """Keep the event."""
        self.events.append(event)

    async def flush(self) -> None:
        """Nothing buffered - present for the sink protocol."""


class TestStreamBounds:
    async def test_count_bound(self):
        sink = CollectSink()
        emitted = await stream_events(make_factory(), sink, rate_eps=200.0, count=30)
        assert emitted == 30
        assert len(sink.events) == 30
        for event in sink.events:
            assert event["tags"]["synthetic"] is True

    async def test_duration_bound(self):
        sink = CollectSink()
        emitted = await stream_events(make_factory(), sink, rate_eps=50.0, duration_s=0.5)
        # Poisson at 50 eps for 0.5s: mean ~25, generous bounds for CI jitter.
        assert 3 <= emitted <= 80
        assert len(sink.events) == emitted

    async def test_rate_capped_still_completes(self):
        sink = CollectSink()
        emitted = await stream_events(make_factory(), sink, rate_eps=10**6, count=20)
        assert emitted == 20

    async def test_missing_bound_rejected(self):
        with pytest.raises(SyntheticDataError, match="bound"):
            await stream_events(make_factory(), CollectSink(), rate_eps=5.0)

    async def test_bad_rate_rejected(self):
        with pytest.raises(SyntheticDataError, match="rate"):
            await stream_events(make_factory(), CollectSink(), rate_eps=0, count=1)


class TestHttpPostSink:
    async def test_posts_to_the_exact_path(self):
        # A real local HTTP server captures the request line - the receiver's
        # ingest route is exact-path, so /ingest must never become /ingest/.
        import asyncio

        seen: list[str] = []

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            request_line = (await reader.readline()).decode()
            seen.append(request_line.split(" ")[1])
            while (await reader.readline()) not in (b"\r\n", b""):
                pass
            writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            sink = HttpPostSink(f"http://127.0.0.1:{port}/ingest", batch_max=1, timeout=5.0)
            await sink({"probe": 1})
            await sink.flush()
        finally:
            server.close()
            await server.wait_closed()
        assert seen == ["/ingest"]
        assert sink.sent == 1
        assert sink.failed == 0

    async def test_ndjson_batch_and_header_passthrough(self):
        import asyncio

        captured: dict[str, str | int] = {}

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readline()
            length = 0
            while True:
                header = (await reader.readline()).decode()
                if header in ("\r\n", ""):
                    break
                name, _, value = header.partition(":")
                lowered = name.strip().lower()
                if lowered == "content-length":
                    length = int(value.strip())
                elif lowered in ("content-type", "x-demo-token"):
                    captured[lowered] = value.strip()
            body = await reader.readexactly(length)
            captured["lines"] = len(body.decode().splitlines())
            writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            sink = HttpPostSink(
                f"http://127.0.0.1:{port}/ingest",
                headers={"X-Demo-Token": "demo-value"},
                batch_max=3,
                ndjson=True,
                timeout=5.0,
            )
            for i in range(3):
                await sink({"n": i})
            await sink.aclose()
        finally:
            server.close()
            await server.wait_closed()
        assert sink.sent == 3
        assert captured["content-type"] == "application/x-ndjson"
        assert captured["x-demo-token"] == "demo-value"
        assert captured["lines"] == 3

    @pytest.mark.parametrize(
        ("grace", "expected"),
        [(30.0, (1, 0, 2)), (0.0, (0, 1, 1))],
        ids=["within_grace_retried", "past_grace_failed"],
    )
    async def test_refused_token(self, grace: float, expected: tuple[int, int, int]):
        import asyncio
        import time

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readline()
            length = 0
            while True:
                header = (await reader.readline()).decode()
                if header in ("\r\n", ""):
                    break
                name, _, value = header.partition(":")
                if name.strip().lower() == "content-length":
                    length = int(value.strip())
            await reader.readexactly(length)
            requests.append(1)
            status = b"401 Unauthorized" if len(requests) == 1 else b"202 Accepted"
            writer.write(
                b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            writer.close()

        requests: list[int] = []
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            sink = HttpPostSink(
                f"http://127.0.0.1:{port}/ingest",
                batch_max=1,
                refused_until=time.time() + grace,
                timeout=5.0,
            )
            await sink({"n": 1})
            await sink.aclose()
        finally:
            server.close()
            await server.wait_closed()
        assert (sink.sent, sink.failed, len(requests)) == expected

    async def test_unreachable_endpoint_degrades_not_dies(self):
        # Port 9 (discard) is closed on any sane host - a real connection
        # failure with no service to mock.
        sink = HttpPostSink("http://127.0.0.1:9/ingest", batch_max=2, timeout=1.0)
        emitted = await stream_events(make_factory(), sink, rate_eps=200.0, count=3)
        assert emitted == 3
        assert sink.failed == 3
        assert sink.sent == 0

    def test_bad_batch_max_rejected(self):
        with pytest.raises(SyntheticDataError, match="batch_max"):
            HttpPostSink("http://127.0.0.1:9/", batch_max=0)
