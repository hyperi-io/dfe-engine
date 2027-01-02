#  Project:      dfe-engine
#  File:         hyperdx/engine_sources.py
#  Purpose:      The HyperDX sources the engine owns, over all_sources and the dead-letter table, on every team
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The HyperDX sources the engine owns, ``all_sources`` and ``dlq``, and the ones every deployed DFE source needs.

The DFE Throughput dashboard reads every source's rows through ``all_sources``, and ``dlq`` shows the dead letters every app writes. The fork skips a provisioned dashboard on any team missing a source it reads, so a HyperDX that boots after the engine must still end up with both: :class:`EngineSourcesRegistration` keeps trying, backing off while HyperDX stays away.

A deploy made while HyperDX was away wrote no HyperDX source for its table. Each attempt therefore sends every deployed DFE source too, which the fork's upsert takes without harm, and a deploy that HyperDX did not take asks for another pass.
"""

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from scalo.logger import logger

from dfe_engine.clickhouse.all_sources import (
    ALL_SOURCES,
    ALL_SOURCES_COLUMNS,
    ALL_SOURCES_TIMESTAMP,
)
from dfe_engine.http_errors import describe_http_error
from dfe_engine.hyperdx.client import RETRY_AFTER_SECONDS
from dfe_engine.hyperdx.sources import (
    DfeSourcesClient,
    ensure_dfe_source,
    ensure_source,
    remove_source,
)
from dfe_engine.schema.plan import object_names
from dfe_engine.yaml_utils import STORED_YAML_ERRORS

if TYPE_CHECKING:
    from dfe_engine.source.models import Source

__all__ = [
    "CONSOLE_SOURCES",
    "DLQ_TABLE_ID",
    "DLQ_TIMESTAMP",
    "MAX_RETRY_SECONDS",
    "DeployedSource",
    "EngineSourcesRegistration",
    "LoadedSources",
    "load_deployed_sources",
    "register_all_sources",
    "register_dlq_source",
]

# The longest wait between registration attempts while HyperDX stays down or keeps refusing.
MAX_RETRY_SECONDS = 900.0

# The manifest id of the dead-letter table, whose name the HyperDX source also takes.
DLQ_TABLE_ID = "data.dlq"

# What every team can read besides the DFE sources: the two dfe-hyperdx seeds, and the engine's own.
CONSOLE_SOURCES = ("main", "hunts", ALL_SOURCES, "dlq")

# When the entry was dead-lettered, which every entry carries.
DLQ_TIMESTAMP = "_timestamp"


async def register_all_sources(*, client: DfeSourcesClient, database: str) -> list[str] | None:
    """Create or update the all_sources HyperDX source on every team, or None when HyperDX did not take it."""
    return await ensure_source(
        client=client,
        columns=ALL_SOURCES_COLUMNS,
        database=database,
        name=ALL_SOURCES,
        table=ALL_SOURCES,
        timestamp=ALL_SOURCES_TIMESTAMP,
    )


async def register_dlq_source(*, client: DfeSourcesClient, database: str) -> list[str] | None:
    """Create or update the dlq HyperDX source on every team, or None when HyperDX did not take it."""
    table = object_names(DLQ_TABLE_ID, data_database=database)[DLQ_TABLE_ID]
    return await ensure_source(
        client=client,
        columns=(DLQ_TIMESTAMP,),
        database=database,
        name=table,
        table=table,
        timestamp=DLQ_TIMESTAMP,
    )


_REGISTRATIONS = (register_all_sources, register_dlq_source)


@dataclass(frozen=True, slots=True)
class DeployedSource:
    """A deployed DFE source and the columns its deploy sent to HyperDX, which pick its timestamp."""

    source: Source
    columns: tuple[str, ...]


class LoadedSources(list[DeployedSource]):
    """The deployed sources one load read.

    Attributes:
        unread: Sources left out because their deploy record didn't load.
    """

    def __init__(self) -> None:
        """Start with no source loaded."""
        super().__init__()
        self.unread: list[str] = []


def load_deployed_sources(*, registry: Any, settings: Any) -> LoadedSources:
    """Every deployed, non-core source in *registry* with the columns its deploy sent to HyperDX.

    The columns are the ones the deploy recorded, never a fresh build: the table was made under the defaults of that day, and a build under today's could name a column the table lacks. A source with no record, deployed before the columns were kept, is skipped with a warning until it is deployed again. Blocking, so a caller on the event loop hands it to a thread.
    """
    from dfe_engine.source.deployment import SourceDeploymentStore

    store = SourceDeploymentStore.from_settings(settings)
    loaded = LoadedSources()
    for source in registry.get_all_sources():
        if not source.deployed_version or registry.is_core(source.source):
            continue
        try:
            deploy = store.load_deploy(source.source, source.deployed_version)
        except (*STORED_YAML_ERRORS, OSError) as exc:
            logger.warning(
                "HyperDX source skipped, its deploy record does not load",
                source=source.source,
                error=str(exc),
            )
            loaded.unread.append(source.source)
            continue
        if deploy is None or deploy.hyperdx_source_columns is None:
            logger.warning(
                "HyperDX source skipped, its deploy kept no columns, so deploy it again",
                source=source.source,
            )
            continue
        loaded.append(DeployedSource(source=source, columns=tuple(deploy.hyperdx_source_columns)))
    return loaded


def _no_deployed_sources() -> Sequence[DeployedSource]:
    """The loader of a registration that covers only the engine's own sources."""
    return ()


class EngineSourcesRegistration:
    """Register the engine's HyperDX sources and every deployed DFE source, trying again until HyperDX takes every one.

    An attempt that couldn't load a source's deploy record sends the others and counts as unfinished.

    The wait starts at *first_retry_seconds* and doubles after each failed attempt up to *max_retry_seconds*, so a HyperDX that is down, or refuses a source for good, costs one attempt every few minutes rather than one a minute. *deployed_sources* is a blocking callable returning the DFE sources to send each attempt, read afresh so a source deployed or removed between attempts is judged as it stands. *stored_names* is a blocking callable returning the name of every source main stores, readable or not.
    """

    def __init__(
        self,
        *,
        client: DfeSourcesClient,
        database: str,
        deployed_sources: Callable[[], Sequence[DeployedSource]] = _no_deployed_sources,
        stored_names: Callable[[], Collection[str]] = tuple,
        first_retry_seconds: float = RETRY_AFTER_SECONDS,
        max_retry_seconds: float = MAX_RETRY_SECONDS,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        """Hold the client and the back-off. Nothing runs until attempt, run or start."""
        self._again = asyncio.Event()
        self._client = client
        self._database = database
        self._deployed_sources = deployed_sources
        self._stored_names = stored_names
        self._failing = False
        self._stopped = False
        self._task: asyncio.Task[None] | None = None
        self._first_retry_seconds = first_retry_seconds
        self._max_retry_seconds = max_retry_seconds
        self._sleep = sleep

    def _failed(self, *, fields: Mapping[str, object]) -> None:
        """Warn on the first failure of a run of them, and stay quiet for the rest."""
        if not (self._failing):
            logger.warning(
                "HyperDX engine sources not registered, trying again until they are",
                max_retry_seconds=self._max_retry_seconds,
                retry_seconds=self._first_retry_seconds,
                **fields,
            )
        self._failing = True

    async def attempt(self) -> bool:
        """Try every registration and every deployed source once and report whether HyperDX took them all."""
        teams: list[list[str] | None] = []
        try:
            for register in _REGISTRATIONS:
                teams.append(await register(client=self._client, database=self._database))
            sent = await asyncio.to_thread(self._deployed_sources)
            for deployed in sent:
                teams.append(
                    await ensure_dfe_source(
                        self._client,
                        source=deployed.source,
                        database=self._database,
                        columns=deployed.columns,
                    )
                )
            # A source deleted meanwhile had its entry removed before this put it back.
            left = set(await asyncio.to_thread(self._stored_names))
            # Main always stores the core sources, so an empty listing is a main not read.
            for name in sorted({d.source.source for d in sent} - left) if left else ():
                if not await remove_source(self._client, name=name):
                    teams.append(None)
        except Exception as exc:  # the retry outlives any one failure
            self._failed(fields=describe_http_error(exc=exc))
            return False
        unread = sent.unread if isinstance(sent, LoadedSources) else []
        if None in teams or unread:
            self._failed(fields={"unread_sources": unread} if unread else {})
            return False
        logger.info("HyperDX engine sources registered", teams=min(len(t or []) for t in teams))
        self._failing = False
        return True

    async def run(self) -> None:
        """Attempt the registration until HyperDX takes it, doubling the wait after each failure.

        A source deployed mid-attempt is never missed, because a pass asked for then follows before this returns. One asked for during a wait ends it, and the next wait is the first one again.
        """
        wait_seconds = self._first_retry_seconds
        while True:
            self._again.clear()
            if await self.attempt():
                if not self._again.is_set():
                    return
            else:
                await self._sleep_until_asked(wait_seconds)
            if self._again.is_set():
                wait_seconds = self._first_retry_seconds
            else:
                wait_seconds = min(wait_seconds * 2, self._max_retry_seconds)

    async def _sleep_until_asked(self, seconds: float) -> None:
        """Sleep for *seconds*, or until another pass is asked for."""
        # Positional: the Callable type fixes no parameter name.
        waits = (
            asyncio.ensure_future(self._sleep(seconds)),
            asyncio.ensure_future(self._again.wait()),
        )
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()

    @property
    def task(self) -> asyncio.Task[None] | None:
        """The registration's current background run, None before start."""
        return self._task

    def start(self) -> asyncio.Task[None]:
        """Run the registration in the background and return its task."""
        self._task = asyncio.create_task(self.run(), name="hyperdx-engine-sources")
        return self._task

    def reconcile_soon(self) -> None:
        """Ask for another pass over every deployed source, starting a run when none is going. Never raises or waits."""
        self._again.set()
        if self._stopped or (self._task is not None and not self._task.done()):
            return
        self.start()

    async def stop(self) -> None:
        """Cancel the background run and refuse any further one."""
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
