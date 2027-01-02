#  Project:      dfe-engine
#  File:         tests/unit/test_hyperdx/test_engine_sources.py
#  Purpose:      The engine's own HyperDX sources and the registration that retries them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The all_sources and dlq HyperDX sources point every team at their tables, and their registration backs off while HyperDX stays away and sends every deployed DFE source once it answers."""

import asyncio
import functools
from pathlib import Path

import pytest

from dfe_engine.hyperdx.engine_sources import (
    DeployedSource,
    load_deployed_sources,
    register_all_sources,
    register_dlq_source,
)
from dfe_engine.hyperdx.sources import ensure_dfe_source
from dfe_engine.settings import (
    APISettings,
    AuthSettings,
    DFESettings,
    LocalAuthSettings,
    SourceSettings,
)
from dfe_engine.source.deployment import SchemaDeployResult, SourceDeploymentStore
from dfe_engine.source.models import Source
from tests.unit.test_hyperdx.factories import (
    make_deployed_source,
    make_engine_sources_registration,
    make_exploding_hyperdx,
    make_fake_hyperdx,
)
from tests.unit.test_source.factories import make_source_registry

NOT_REGISTERED = "HyperDX engine sources not registered, trying again until they are"
REGISTERED = "HyperDX engine sources registered"
NO_COLUMNS = "HyperDX source skipped, its deploy kept no columns, so deploy it again"
NOT_LOADED = "HyperDX source skipped, its deploy record does not load"
ENGINE_SOURCES = ["all_sources", "dlq"]


def _registration_events(*, events: list[dict]) -> list[str]:
    """The registration's own log lines, in order."""
    return [entry["event"] for entry in events if entry["event"] in (NOT_REGISTERED, REGISTERED)]


def _log_spec(*, database: str, table: str, timestamp: str) -> dict:
    """The fork source body every engine source shares, over one table."""
    return {
        "kind": "log",
        "from": {"databaseName": database, "tableName": table},
        "timestampValueExpression": timestamp,
        "displayedTimestampValueExpression": timestamp,
        "implicitColumnExpression": "_json",
        "bodyExpression": "_json",
        "defaultTableSelectExpression": f"{timestamp},_json",
    }


@pytest.mark.parametrize(
    ("register", "name", "timestamp"),
    [
        (register_all_sources, "all_sources", "_timestamp_load"),
        (register_dlq_source, "dlq", "_timestamp"),
    ],
)
async def test_each_source_points_every_team_at_its_table(register, name, timestamp):
    client = make_fake_hyperdx()

    await register(client=client, database="dfe_prod")

    assert client.sources == {name: _log_spec(database="dfe_prod", table=name, timestamp=timestamp)}


class TestEngineSourcesRegistration:
    class TestAttempt:
        async def test_registers_both_once_hyperdx_answers(self):
            client = make_fake_hyperdx(reachable=False)
            registration = make_engine_sources_registration(client=client)

            await registration.attempt()
            client.reachable = True
            registered = await registration.attempt()

            assert (registered, sorted(client.sources)) == (True, ENGINE_SOURCES)

        async def test_logs_only_when_the_outcome_changes(self, audit_events: list[dict]):
            client = make_fake_hyperdx(reachable=False)
            registration = make_engine_sources_registration(client=client)

            for _attempt in range(3):
                await registration.attempt()
            client.reachable = True
            await registration.attempt()

            assert _registration_events(events=audit_events) == [NOT_REGISTERED, REGISTERED]

        async def test_a_raising_client_is_a_failed_attempt(self):
            registration = make_engine_sources_registration(client=make_exploding_hyperdx())

            assert await registration.attempt() is False

    class TestRun:
        async def test_doubles_the_wait_up_to_the_cap(self):
            async def sleep(seconds: float) -> None:
                waits.append(seconds)
                if len(waits) == 6:
                    client.reachable = True

            client = make_fake_hyperdx(reachable=False)
            waits = []
            registration = make_engine_sources_registration(
                client=client, first_retry_seconds=60.0, max_retry_seconds=900.0, sleep=sleep
            )

            await registration.run()

            assert (waits, sorted(client.sources)) == (
                [60.0, 120.0, 240.0, 480.0, 900.0, 900.0],
                ENGINE_SOURCES,
            )

        async def test_registered_at_once_never_waits(self):
            async def sleep(seconds: float) -> None:
                waits.append(seconds)

            client = make_fake_hyperdx()
            waits = []
            registration = make_engine_sources_registration(client=client, sleep=sleep)

            await registration.run()

            assert (waits, sorted(client.sources)) == ([], ENGINE_SOURCES)


class TestDeployedSources:
    async def test_a_source_deployed_while_hyperdx_refused_is_sent_on_the_next_attempt(self):
        client = make_fake_hyperdx(refusing_first_put=["cisco-asa"])
        registration = make_engine_sources_registration(
            client=client, deployed_sources=lambda: [make_deployed_source(name="cisco-asa")]
        )

        first = await registration.attempt()
        second = await registration.attempt()

        assert (first, second, client.sources["cisco-asa"]) == (
            False,
            True,
            _log_spec(database="dfe", table="cisco-asa", timestamp="_timestamp"),
        )

    async def test_hyperdx_still_down_lands_nothing_and_raises_nothing(self):
        client = make_fake_hyperdx(reachable=False)
        registration = make_engine_sources_registration(
            client=client, deployed_sources=lambda: [make_deployed_source(name="cisco-asa")]
        )

        attempts = [await registration.attempt() for _attempt in range(2)]

        assert (attempts, client.sources, client.puts) == ([False, False], {}, 0)

    async def test_a_source_removed_between_attempts_is_not_sent(self):
        deployed = [make_deployed_source(name="cisco-asa"), make_deployed_source(name="fortinet")]
        client = make_fake_hyperdx(refusing_first_put=["cisco-asa", "fortinet"])
        registration = make_engine_sources_registration(
            client=client, deployed_sources=lambda: list(deployed)
        )

        await registration.attempt()
        deployed.pop()
        await registration.attempt()

        assert sorted(client.sources) == ["all_sources", "cisco-asa", "dlq"]

    async def test_one_source_refused_does_not_hold_back_the_rest(self):
        names = [f"source-{index:02d}" for index in range(25)]
        client = make_fake_hyperdx(refusing_first_put=[names[0]])
        registration = make_engine_sources_registration(
            client=client, deployed_sources=lambda: [make_deployed_source(name=n) for n in names]
        )

        first = await registration.attempt()
        landed_after_first = sorted(set(client.sources) - set(ENGINE_SOURCES))
        second = await registration.attempt()

        assert (
            first,
            landed_after_first,
            second,
            sorted(set(client.sources) - set(ENGINE_SOURCES)),
        ) == (
            False,
            names[1:],
            True,
            names,
        )

    async def test_a_source_without_a_timestamp_column_keeps_the_attempt_failing(self):
        client = make_fake_hyperdx()
        registration = make_engine_sources_registration(
            client=client,
            deployed_sources=lambda: [make_deployed_source(columns=("_json",), name="odd")],
        )

        assert (await registration.attempt(), "odd" in client.sources) == (False, False)

    async def test_a_loader_that_raises_is_a_failed_attempt(self):
        def unreadable() -> list:
            raise OSError("registry unreadable")

        registration = make_engine_sources_registration(
            client=make_fake_hyperdx(), deployed_sources=unreadable
        )

        assert await registration.attempt() is False

    async def test_a_refused_deploy_asks_for_another_pass_after_the_run_ended(self):
        deployed: list[DeployedSource] = []
        client = make_fake_hyperdx()
        registration = make_engine_sources_registration(
            client=client, deployed_sources=lambda: list(deployed)
        )
        await registration.start()
        deployed.append(make_deployed_source(name="cisco-asa"))

        registration.reconcile_soon()
        restarted = registration.task
        assert restarted is not None
        await restarted

        assert "cisco-asa" in client.sources

    async def test_a_pass_asked_for_mid_attempt_is_made_before_the_run_ends(self):
        loads: list[int] = []

        def load() -> list[DeployedSource]:
            loads.append(len(loads))
            if len(loads) == 1:
                registration.reconcile_soon()
            return []

        registration = make_engine_sources_registration(
            client=make_fake_hyperdx(), deployed_sources=load
        )

        await registration.start()

        assert loads == [0, 1]

    async def test_a_pass_asked_for_during_a_wait_ends_it_and_the_next_is_the_first_again(self):
        async def sleep(seconds: float) -> None:
            waits.append(seconds)
            if len(waits) == 2:
                registration.reconcile_soon()
                await asyncio.Event().wait()
            if len(waits) == 3:
                client.reachable = True

        client = make_fake_hyperdx(reachable=False)
        waits: list[float] = []
        registration = make_engine_sources_registration(
            client=client, first_retry_seconds=60.0, max_retry_seconds=900.0, sleep=sleep
        )

        async with asyncio.timeout(10):
            await registration.start()

        assert waits == [60.0, 120.0, 60.0]

    @pytest.mark.parametrize(("stored", "left"), [(["kept"], False), ([], True)])
    async def test_a_source_deleted_as_it_is_sent_leaves_no_entry(
        self, stored: list[str], left: bool
    ):
        kept, gone = make_deployed_source(name="kept"), make_deployed_source(name="gone")
        client = make_fake_hyperdx()
        registration = make_engine_sources_registration(
            client=client, deployed_sources=lambda: [kept, gone], stored_names=lambda: stored
        )

        await registration.start()

        # Main always stores a source, so an empty list is one that wasn't read.
        assert ("kept" in client.sources, "gone" in client.sources) == (True, left)

    async def test_a_stopped_registration_starts_no_further_run(self):
        registration = make_engine_sources_registration(client=make_fake_hyperdx())
        stopped = registration.start()
        await registration.stop()

        registration.reconcile_soon()

        assert (registration.task is stopped, stopped.cancelled()) == (True, True)


class TestLoadDeployedSources:
    @pytest.fixture
    def settings(self, tmp_path: Path) -> DFESettings:
        return DFESettings(
            api=APISettings(jwt_secret="test-secret-key-for-unit-tests-hmac32"),
            auth=AuthSettings(
                enabled=True, local=LocalAuthSettings(admin_password="test-admin-pw")
            ),
            source=SourceSettings(sources_dir=str(tmp_path / "sources")),
        )

    @staticmethod
    def _deploy(
        *, columns: list[str] | None, deployed_version: str | None, name: str, settings: DFESettings
    ) -> Source:
        """Save *name* in the registry and, when it has columns, the deploy record a deploy writes."""
        source = make_deployed_source(name=name).source.model_copy(
            update={"deployed_version": deployed_version}
        )
        registry = make_source_registry(sources_directory=Path(settings.source.sources_dir))
        registry.save_source(source)
        SourceDeploymentStore.from_settings(settings).save_deploy(
            SchemaDeployResult(
                source_name=name,
                version="1.0.0",
                dry_run=False,
                applied=True,
                create_table=f"CREATE TABLE {name}",
                hyperdx_source_columns=columns,
            ),
            source,
        )
        return source

    def test_reads_the_columns_each_deploy_recorded_and_skips_the_rest(
        self, audit_events: list[dict], settings: DFESettings
    ):
        self._deploy(
            columns=["_timestamp_load", "_json"],
            deployed_version="1.0.0",
            name="cisco-asa",
            settings=settings,
        )
        self._deploy(columns=None, deployed_version="1.0.0", name="fortinet", settings=settings)
        self._deploy(columns=["_json"], deployed_version=None, name="zeek", settings=settings)
        registry = make_source_registry(sources_directory=Path(settings.source.sources_dir))

        loaded = load_deployed_sources(registry=registry, settings=settings)

        assert (
            [(entry.source.source, entry.columns) for entry in loaded],
            [e["source"] for e in audit_events if e["event"] == NO_COLUMNS],
        ) == ([("cisco-asa", ("_timestamp_load", "_json"))], ["fortinet"])

    @pytest.mark.parametrize(
        "record",
        ["versions: [", "- a list", "source: another\n"],
        ids=["not YAML", "not a mapping", "another source's"],
    )
    def test_a_deploy_record_that_does_not_load_skips_its_source_alone(
        self, record: str, audit_events: list[dict], settings: DFESettings
    ):
        for name in ("cisco-asa", "fortinet"):
            self._deploy(columns=["_json"], deployed_version="1.0.0", name=name, settings=settings)
        store = SourceDeploymentStore.from_settings(settings)
        (store.deploys_dir / "cisco-asa.yaml").write_text(record, encoding="utf-8")
        registry = make_source_registry(sources_directory=Path(settings.source.sources_dir))

        loaded = load_deployed_sources(registry=registry, settings=settings)

        assert (
            [entry.source.source for entry in loaded],
            [e["source"] for e in audit_events if e["event"] == NOT_LOADED],
        ) == (["fortinet"], ["cisco-asa"])

    async def test_a_source_whose_record_is_repaired_arrives_on_the_next_attempt(
        self, settings: DFESettings
    ):
        for name in ("cisco-asa", "fortinet"):
            self._deploy(
                columns=["_timestamp_load", "_json"],
                deployed_version="1.0.0",
                name=name,
                settings=settings,
            )
        record = SourceDeploymentStore.from_settings(settings).deploys_dir / "cisco-asa.yaml"
        whole = record.read_text(encoding="utf-8")
        record.write_text("versions: [", encoding="utf-8")
        registry = make_source_registry(sources_directory=Path(settings.source.sources_dir))
        client = make_fake_hyperdx()
        registration = make_engine_sources_registration(
            client=client,
            deployed_sources=functools.partial(
                load_deployed_sources, registry=registry, settings=settings
            ),
        )

        broken = await registration.attempt()
        sent = {"cisco-asa", "fortinet"} & set(client.sources)
        record.write_text(whole, encoding="utf-8")
        repaired = await registration.attempt()

        assert (broken, sent, repaired) == (False, {"fortinet"}, True)
        assert "cisco-asa" in client.sources

    @pytest.mark.parametrize(
        "columns",
        [
            ["_timestamp_load", "_timestamp", "_org_id", "_json"],
            ["_timestamp_load", "_org_id", "_json"],
        ],
        ids=["event time", "insert time only"],
    )
    async def test_the_registration_sends_the_spec_the_deploy_sent(
        self, columns: list[str], settings: DFESettings
    ):
        source = self._deploy(
            columns=columns, deployed_version="1.0.0", name="cisco-asa", settings=settings
        )
        registry = make_source_registry(sources_directory=Path(settings.source.sources_dir))
        from_deploy = make_fake_hyperdx()
        from_registration = make_fake_hyperdx()

        await ensure_dfe_source(from_deploy, source=source, database="dfe", columns=columns)
        registration = make_engine_sources_registration(
            client=from_registration,
            deployed_sources=functools.partial(
                load_deployed_sources, registry=registry, settings=settings
            ),
        )
        await registration.attempt()

        assert from_registration.sources["cisco-asa"] == from_deploy.sources["cisco-asa"]
