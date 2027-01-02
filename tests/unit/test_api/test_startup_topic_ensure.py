#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_startup_topic_ensure.py
#  Purpose:      The startup topic ensure pass never holds the lifespan on a dead broker
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Startup ensures every carried source's topics in the background, never before it serves.

FastAPI answers nothing, ``/livez`` included, until the lifespan's startup returns,
and with the broker down each admin call waits out its librdkafka timeout. Real
lifespan over a local-only deploy repo, with a broker address nothing listens on.
"""

import asyncio
import contextlib
import os
import secrets
import socket
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from confluent_kafka.admin import AdminClient
from fastapi.testclient import TestClient

from dfe_engine.api.app import _ensure_startup_topics, create_app
from dfe_engine.api.deps import _registries
from dfe_engine.kafka.topics import TopicEnsureResult
from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.orgs.wec import WEC_BOOKMARK_TOPIC
from dfe_engine.settings import (
    APISettings,
    AuthSettings,
    ClickHouseSettings,
    DFESettings,
    GitopsPackSettings,
    GitopsSettings,
    HuntsSettings,
    KafkaSettings,
    LocalAuthSettings,
    SchemasSettings,
    SecretsSettings,
    ServicesSettings,
    SourceSettings,
)
from dfe_engine.source.registry import SourceNotFoundError
from tests.support.accounts import admin_on_its_own_password, session_token
from tests.support.core_sources import write_landing_definition
from tests.support.present import present

# How long TopicAdmin.list_topic_names, the ensure pass's broker call, waits for an answer.
LIST_TOPICS_TIMEOUT_SECONDS = 10.0
NAME = "syslog"
ADMIN_PASSWORD = secrets.token_urlsafe(16)


def _dead_broker() -> str:
    """An address on this host that nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"127.0.0.1:{port}"


def _settings(tmp_path: Path, *, ensure_topics: bool | None) -> DFESettings:
    """A bus deployment with a deploy repo, whose broker never answers."""
    for sub in ("sources", "services", "rules", "hunts", "auth", "schemas", "secrets", "orgs"):
        (tmp_path / sub).mkdir(exist_ok=True)
    write_landing_definition(schemas_dir=tmp_path / "schemas")
    return DFESettings(
        env="dev",
        config_dir=str(tmp_path),
        clickhouse=ClickHouseSettings(bootstrap_tables=False),
        kafka=KafkaSettings(bootstrap_servers=_dead_broker(), ensure_topics=ensure_topics),
        source=SourceSettings(sources_dir=str(tmp_path / "sources")),
        services=ServicesSettings(config_yaml_dir=str(tmp_path / "services")),
        schemas=SchemasSettings(schemas_dir=str(tmp_path / "schemas")),
        hunts=HuntsSettings(rules_dir=str(tmp_path / "rules"), hunt_dir=str(tmp_path / "hunts")),
        auth=AuthSettings(
            enabled=True,
            auth_dir=str(tmp_path / "auth"),
            local=LocalAuthSettings(enabled=True, admin_password=ADMIN_PASSWORD),
        ),
        secrets=SecretsSettings(provider="file", path=str(tmp_path / "secrets")),
        api=APISettings(jwt_secret="test-secret-key-for-unit-tests-hmac32"),
        gitops=GitopsSettings(
            enabled=True,
            local_path=str(tmp_path / "deploy"),
            push=False,
            mode="solo",
            pack=GitopsPackSettings(interval_seconds=3600.0),
        ),
    )


def _carry_a_source(settings: DFESettings) -> None:
    """Write one source into the deploy repo, as a restart finds it."""
    app = create_app(settings=settings)
    body = {
        "source": NAME,
        "display_name": "Syslog",
        "enabled": True,
        "match": {"field": "tags.collector.type", "value": NAME},
        "header": {"type": "timeseries", "version": "1.0.0"},
    }
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            token = session_token(
                app, settings, {"sub": "admin", "org_id": "test-org", "roles": ["admin"]}
            )
            admin_on_its_own_password(app)
            created = client.post(
                "/api/v1/sources", json=body, headers={"Authorization": f"Bearer {token}"}
            )
            assert created.status_code == 201, created.text
    finally:
        _registries.clear()


class _Sources:
    """A source registry holding *names*, counting how often all of it is read."""

    def __init__(self, *names: str) -> None:
        self.names = names
        self.listings = 0

    def get_all_sources(self) -> list[SimpleNamespace]:
        self.listings += 1
        return [SimpleNamespace(source=name) for name in self.names]

    def get_source(self, name: str) -> SimpleNamespace:
        if name not in self.names:
            raise SourceNotFoundError(name)
        return SimpleNamespace(source=name)


def _fake_broker(monkeypatch, *, listed=set) -> None:
    """A broker for the ensure pass, holding one topic spec for each source."""
    broker = SimpleNamespace(list_topic_names=listed)
    monkeypatch.setattr("dfe_engine.kafka.topics.build_admin", lambda **_: broker)
    monkeypatch.setattr("dfe_engine.kafka.topics.source_replication_factor", lambda *_, **__: 1)
    monkeypatch.setattr(
        "dfe_engine.kafka.topics.deployment_topic_specs",
        lambda source, *_, **__: [SimpleNamespace(name=source.source)],
    )
    monkeypatch.setattr(
        "dfe_engine.kafka.topics.ensure_topics",
        lambda specs, **_: TopicEnsureResult(created=[spec.name for spec in specs]),
    )
    monkeypatch.setattr("dfe_engine.kafka.topics.topics_managed_at_startup", lambda _: True)


def test_a_dead_broker_never_holds_startup_and_the_ensure_pass_still_runs(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, ensure_topics=True)
    _carry_a_source(settings)
    # The real librdkafka client in place of the unit tier's guard, so a call waits as it would.
    monkeypatch.setattr("dfe_engine.kafka.topics.AdminClient", AdminClient)
    app = create_app(settings=settings)
    try:
        began = time.monotonic()
        with TestClient(app, raise_server_exceptions=False) as client:
            assert time.monotonic() - began < LIST_TOPICS_TIMEOUT_SECONDS / 2
            assert client.get("/livez").status_code == 200
            ensure = app.state.startup_topic_ensure
            deadline = time.monotonic() + 6 * LIST_TOPICS_TIMEOUT_SECONDS
            while not ensure.done():
                assert time.monotonic() < deadline, "the startup ensure pass never finished"
                time.sleep(0.2)
            result = ensure.result()
    finally:
        _registries.clear()

    assert result is not None
    assert result.created == []
    assert f"{NAME}_land" in [name for name, _reason in result.failed]


def test_left_unset_the_pass_is_never_started(tmp_path: Path) -> None:
    settings = _settings(tmp_path, ensure_topics=None)
    app = create_app(settings=settings)
    try:
        with TestClient(app, raise_server_exceptions=False):
            assert getattr(app.state, "startup_topic_ensure", None) is None
    finally:
        _registries.clear()


def test_left_unset_the_pass_still_runs_for_a_windows_credential(tmp_path: Path) -> None:
    settings = _settings(tmp_path, ensure_topics=None)
    row = IngestCredential.model_validate(
        {
            "name": "hosts",
            "org": "acme",
            "orgs": ["acme"],
            "default_org": "acme",
            "wec": {"ca_files": ["/ca.pem"], "names": ["*.acme.example"]},
        }
    )
    try:
        app = create_app(settings=settings)
        with TestClient(app, raise_server_exceptions=False):
            app.state.org_registry.ingest_credentials.put(row, new=True)
        _registries.clear()
        app = create_app(settings=settings)
        with TestClient(app, raise_server_exceptions=False) as client:
            result = present(client.portal).call(
                asyncio.wait_for, app.state.startup_topic_ensure, 60
            )
    finally:
        _registries.clear()

    assert [name for name, _reason in result.failed] == [WEC_BOOKMARK_TOPIC]


@pytest.mark.parametrize(
    ("fault", "created"),
    [("ensure_wec_bookmarks", ["syslog_land"]), ("ensure_topics", [WEC_BOOKMARK_TOPIC])],
)
def test_a_fault_in_one_half_keeps_what_the_other_did(monkeypatch, fault, created) -> None:
    def broken(*_, **__):
        raise RuntimeError("the broker went away")

    _fake_broker(monkeypatch)
    monkeypatch.setattr(
        "dfe_engine.kafka.topics.ensure_wec_bookmarks",
        lambda *_: TopicEnsureResult(created=[WEC_BOOKMARK_TOPIC]),
    )
    monkeypatch.setattr(f"dfe_engine.kafka.topics.{fault}", broken)

    result = asyncio.run(
        _ensure_startup_topics(
            _Sources("syslog_land"),
            DFESettings(env="dev"),
            [],
            turn=contextlib.nullcontext,
        )
    )

    assert result.created == created


def test_the_ensure_pass_reads_the_sources_once_a_write_has_finished(monkeypatch) -> None:
    sources = _Sources("syslog_land")
    _fake_broker(monkeypatch)
    monkeypatch.setattr(
        "dfe_engine.kafka.topics.ensure_wec_bookmarks",
        lambda *_: TopicEnsureResult(),
    )

    async def run() -> list[str]:
        write = asyncio.Lock()

        async def ensured() -> list[str]:
            done = await _ensure_startup_topics(
                sources,
                DFESettings(env="dev"),
                [],
                turn=lambda: write,
            )
            return done.created

        async with write:
            task = asyncio.create_task(ensured())
            await asyncio.sleep(0.2)
            sources.names = ()
        return await task

    assert asyncio.run(run()) == []


def test_a_broker_that_does_not_answer_holds_no_write(monkeypatch) -> None:
    def unanswered() -> set[str]:
        raise TimeoutError("no answer")

    _fake_broker(monkeypatch, listed=unanswered)

    def turn():
        raise AssertionError("the pass took a write turn")

    done = asyncio.run(
        _ensure_startup_topics(_Sources(NAME), DFESettings(env="dev"), [], turn=turn)
    )

    assert done.failed == [(NAME, "no answer")]


def test_a_broker_lost_on_the_way_ends_the_pass(monkeypatch) -> None:
    answers = [set()]

    def listed() -> set[str]:
        if not answers:
            raise TimeoutError("no answer")
        return answers.pop()

    _fake_broker(monkeypatch, listed=listed)
    monkeypatch.setattr(
        "dfe_engine.kafka.topics.ensure_topics",
        lambda specs, **_: TopicEnsureResult(failed=[(spec.name, "lost") for spec in specs]),
    )
    sources = _Sources("one", "two", "three")
    turns: list[bool] = []

    @contextlib.asynccontextmanager
    async def turn() -> AsyncGenerator[None]:
        turns.append(True)
        yield

    done = asyncio.run(_ensure_startup_topics(sources, DFESettings(env="dev"), [], turn=turn))

    assert done.failed == [("one", "lost"), ("two", "no answer"), ("three", "no answer")]
    assert (len(turns), sources.listings) == (1, 1)


def test_credentials_that_cannot_be_listed_leave_the_sources_topics_ensured(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path, ensure_topics=True)
    _carry_a_source(settings)
    _fake_broker(monkeypatch)
    app = create_app(settings=settings)
    listdir = os.listdir

    def refuse(path: Any = ".") -> list[str]:
        if Path(path).name == "ingest-credentials":
            raise PermissionError(13, "Permission denied")
        return listdir(path)

    try:
        monkeypatch.setattr(os, "listdir", refuse)
        with TestClient(app, raise_server_exceptions=False) as client:
            assert client.get("/livez").status_code == 200
            result = present(client.portal).call(
                asyncio.wait_for, app.state.startup_topic_ensure, 60
            )
    finally:
        _registries.clear()

    assert NAME in result.created
