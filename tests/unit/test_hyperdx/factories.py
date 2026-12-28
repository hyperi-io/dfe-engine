#  Project:      dfe-engine
#  File:         tests/unit/test_hyperdx/factories.py
#  Purpose:      Factories for hyperdx unit test inputs
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Factories for hyperdx unit test inputs."""

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence

from dfe_engine.hyperdx.client import RETRY_AFTER_SECONDS
from dfe_engine.hyperdx.engine_sources import (
    MAX_RETRY_SECONDS,
    DeployedSource,
    EngineSourcesRegistration,
)
from dfe_engine.hyperdx.sources import DfeSourcesClient
from dfe_engine.source.models import Source
from tests.unit.test_hyperdx.fake_hyperdx import Exploding, FakeHyperDX

TIMESERIES_COLUMNS = ("_timestamp_load", "_timestamp", "_org_id", "_source", "_json")


def make_deployed_source(
    *, columns: Sequence[str] = TIMESERIES_COLUMNS, name: str = "cisco-asa"
) -> DeployedSource:
    """Build a hyperdx.engine_sources.DeployedSource over a real Source deployed at 1.0.0."""
    source = Source.model_validate(
        {
            "source": name,
            "match": {"field": "tags.collector.type", "value": name},
            "deployed_version": "1.0.0",
            "current": "1.0.0",
            "versions": {
                "1.0.0": {
                    "date_time": "2026-01-01",
                    "header": {"type": "timeseries", "version": "1.0.0"},
                }
            },
        }
    )
    return DeployedSource(source=source, columns=tuple(columns))


def make_engine_sources_registration(
    *,
    client: DfeSourcesClient,
    database: str = "dfe",
    deployed_sources: Callable[[], Sequence[DeployedSource]] = tuple,
    stored_names: Callable[[], Collection[str]] = tuple,
    first_retry_seconds: float = RETRY_AFTER_SECONDS,
    max_retry_seconds: float = MAX_RETRY_SECONDS,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> EngineSourcesRegistration:
    """Build a hyperdx.engine_sources.EngineSourcesRegistration."""
    return EngineSourcesRegistration(
        client=client,
        database=database,
        deployed_sources=deployed_sources,
        stored_names=stored_names,
        first_retry_seconds=first_retry_seconds,
        max_retry_seconds=max_retry_seconds,
        sleep=sleep,
    )


def make_exploding_hyperdx() -> Exploding:
    """Build a HyperDX stand-in whose every call raises."""
    return Exploding()


def make_fake_hyperdx(
    *, reachable: bool = True, refusing_first_put: Collection[str] = ()
) -> FakeHyperDX:
    """Build an in-memory HyperDX stand-in."""
    return FakeHyperDX(reachable=reachable, refusing_first_put=refusing_first_put)
