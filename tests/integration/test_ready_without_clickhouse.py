#  Project:      dfe-engine
#  File:         tests/integration/test_ready_without_clickhouse.py
#  Purpose:      A ready pod stays in the Service when its real ClickHouse goes away
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""ClickHouse gates the first ready alone, proved against a real server that goes away."""

import contextlib
import socket
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import clickhouse_connect
import pytest
from dulwich import porcelain
from fastapi.testclient import TestClient
from scalo.metrics import create_metrics

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.settings import ClickHouseResilienceSettings, DFESettings, GitopsSettings
from tests.support.accounts import admin_on_its_own_password, session_token
from tests.support.engine_stack import ADMIN_PASSWORD, api_settings
from tests.support.org_groups import seed_org_group

pytestmark = pytest.mark.integration

_INTERACTIVE_SECONDS = 2.0
_ANSWER_WITHIN_SECONDS = _INTERACTIVE_SECONDS + 3.0
# Far past the limit above, so a read on the data-plane budget fails it.
_DATA_PLANE_SECONDS = 60.0
# The ping has a hard 3 s timeout, and the background watch runs one at a time.
_GAUGE_WAIT_SECONDS = 30.0
# A first schema apply on a fresh server.
_SCHEMA_WAIT_SECONDS = 150.0
_REACHABLE_GAUGE = "api_clickhouse_reachable"

_SOURCE = {
    "source": "reads",
    "display_name": "Reads",
    "enabled": True,
    "match": {"field": "tags.collector.type", "value": "reads"},
    "header": {"type": "timeseries", "version": "1.0.0"},
    "schema_config": {"meta_schema": "meta/syslog"},
}

_CONDITION = {"field": "_org_id", "operator": "equals", "value": "acme"}

_POSTS: list[tuple[str, dict[str, Any]]] = [
    (
        "/api/v1/apps/dfe-transform-vrl/reads/files/transforms/dry-run",
        {"name": "000.vrl", "content": ". = ."},
    ),
    ("/api/v1/queries/views/anything/execute", {}),
    ("/api/v1/queries/raw", {"datasource": "clickhouse:default", "query": "SELECT 1"}),
    ("/api/v1/sources/reads/plan", {}),
    ("/api/v1/sources/reads/sample", {"source": "reads"}),
    ("/api/v1/rules/preview", {"source": "reads", "condition": _CONDITION}),
    ("/api/v1/rules/validate", {"sql": "SELECT * FROM reads"}),
    ("/api/v1/rules-v2/preview", {"source": "reads", "condition": _CONDITION}),
    ("/api/v1/rules-v2/validate", {"sql": "SELECT * FROM reads"}),
    ("/api/v1/schemas/reads/promote-field?dry_run=true", {"json_path": "user.email"}),
]
# What each of those answers with ClickHouse gone, as status and problem code.
_ANSWERS: dict[str, tuple[int, str | None]] = {
    "/api/v1/apps/dfe-transform-vrl/reads/files/transforms/dry-run": (503, "service_unavailable"),
    "/api/v1/queries/views/anything/execute": (503, "service_unavailable"),
    "/api/v1/queries/raw": (503, "service_unavailable"),
    "/api/v1/sources/reads/plan": (503, "clickhouse_unavailable"),
    "/api/v1/sources/reads/sample": (200, None),
    # The rule routes go on without ClickHouse and say what they could not check.
    "/api/v1/rules/preview": (200, None),
    "/api/v1/rules/validate": (200, None),
    "/api/v1/rules-v2/preview": (200, None),
    "/api/v1/rules-v2/validate": (200, None),
    "/api/v1/schemas/reads/promote-field?dry_run=true": (503, "service_unavailable"),
}


class _Relay:
    """A TCP relay to the server that can go silent: it still accepts, and never answers."""

    def __init__(self, target: tuple[str, int]) -> None:
        self._target = target
        self.silent = threading.Event()
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        self._open: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                client, _ = self._server.accept()
                self._open.append(client)
                if self.silent.is_set():
                    continue
                upstream = socket.create_connection(self._target)
                self._open.append(upstream)
                for source, sink in ((client, upstream), (upstream, client)):
                    threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                if not self.silent.is_set():
                    sink.sendall(data)

    def close(self) -> None:
        for sock in [self._server, *self._open]:
            sock.close()


def _deploy_repo(path: Path) -> None:
    """A deploy repo holding a loader instance and a transform instance."""
    path.mkdir()
    porcelain.init(str(path))
    (path / "values").mkdir()
    overlays = []
    for service, instance in (("dfe-loader", "main"), ("dfe-transform-vrl", "reads")):
        overlay = path / "values" / f"{service}-{instance}-values.yaml"
        overlay.write_text(
            f"deploy:\n  service: {service}\n  instance: {instance}\n", encoding="utf-8"
        )
        overlays.append(str(overlay))
    porcelain.add(str(path), paths=overlays)
    porcelain.commit(str(path), message=b"seed", author=b"t <t@t>", committer=b"t <t@t>")


def _engine_settings(ch_params: dict[str, Any], tmp_path: Path) -> DFESettings:
    settings = api_settings(
        ch_params=ch_params,
        database=f"dfe_ready_{uuid.uuid4().hex[:8]}",
        tmp_path=tmp_path,
    )
    _deploy_repo(tmp_path / "deploy")
    # A dev posture, so a test may switch auto-merge on and write without a review.
    settings.env = "dev"
    settings.gitops = GitopsSettings(enabled=True, local_path=str(tmp_path / "deploy"), push=False)
    settings.clickhouse.interactive_budget_seconds = _INTERACTIVE_SECONDS
    settings.clickhouse.reachability_interval_seconds = 0.5
    settings.clickhouse.resilience = ClickHouseResilienceSettings(
        budget_seconds=_DATA_PLANE_SECONDS
    )
    settings.query_views.restricted_password = "reader-pw"
    return settings


def _sign_in(client: TestClient) -> None:
    resp = client.post("/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"


def _timed(send: Callable[[], Any]) -> tuple[Any, float]:
    started = time.monotonic()
    resp = send()
    return resp, time.monotonic() - started


def _wait_for(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


@pytest.fixture
def shared_settings(monkeypatch):
    """The shared ClickHouse manager reads the global settings, so point them at the test's."""

    def use(settings: DFESettings) -> None:
        monkeypatch.setattr("dfe_engine.settings._settings", settings)
        ClickHouseManager.reset_instance()

    yield use
    _registries.clear()
    ClickHouseManager.reset_instance()


def test_a_ready_pod_answers_quickly_once_clickhouse_stops(
    stoppable_clickhouse, tmp_path, shared_settings
):
    ch_params, stop = stoppable_clickhouse
    settings = _engine_settings(ch_params, tmp_path)
    shared_settings(settings)
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    app = create_app(settings=settings, metrics_manager=manager)

    with TestClient(app, raise_server_exceptions=False) as client:
        admin_on_its_own_password(app)
        assert client.get("/readyz").status_code == 200
        _sign_in(client)
        merging = client.put("/api/v1/gitops/auto-merge", json={"enabled": True})
        assert merging.status_code == 200, merging.text
        created = client.post("/api/v1/sources", json=_SOURCE)
        assert created.status_code == 201, created.text
        # A caller held to one org, whose sample has ClickHouse check the table first.
        org = client.post("/api/v1/orgs", json={"name": "acme"})
        assert org.status_code == 201, org.text
        app.state.account_store.create("analyst", "pw-analyst")
        seed_org_group(
            app=app,
            members=["analyst"],
            name="acme-analysts",
            roles=["data_analyst"],
            scope="org:acme",
        )
        analyst = session_token(app, settings, {"sub": "analyst", "org_id": "default"})

        stop()

        ready = client.get("/readyz")
        scoped, scoped_seconds = _timed(
            lambda: client.post(
                "/api/v1/sources/reads/sample",
                json={"source": "reads"},
                headers={"Authorization": f"Bearer {analyst}"},
            )
        )
        status, status_seconds = _timed(lambda: client.get("/api/v1/apps/dfe-loader/main/status"))
        metrics, metrics_seconds = _timed(
            lambda: client.get("/api/v1/apps/dfe-loader/main/metrics")
        )
        posts = {
            path: _timed(lambda path=path, body=body: client.post(path, json=body))
            for path, body in _POSTS
        }

    assert ready.status_code == 200, ready.text
    assert status.status_code == 200, status.text
    assert status.json()["telemetry_unavailable"]
    assert metrics.status_code == 503, metrics.text
    assert metrics.json()["code"] == "metrics_unavailable"
    assert max(status_seconds, metrics_seconds, scoped_seconds) < _ANSWER_WITHIN_SECONDS
    assert (scoped.status_code, scoped.json().get("code")) == (503, "service_unavailable")
    assert [p for p, (_r, s) in posts.items() if s >= _ANSWER_WITHIN_SECONDS] == []
    answered = {p: (r.status_code, r.json().get("code")) for p, (r, _s) in posts.items()}
    assert answered == _ANSWERS, {p: r.text[:300] for p, (r, _s) in posts.items()}


def test_a_pod_whose_schema_cannot_be_applied_is_not_ready(
    stoppable_clickhouse, tmp_path, shared_settings
):
    ch_params, _stop = stoppable_clickhouse
    admin = clickhouse_connect.get_client(**ch_params)
    admin.command("CREATE USER gate IDENTIFIED BY 'gate-pw'")
    admin.command("GRANT SELECT ON *.* TO gate")
    admin.close()
    settings = _engine_settings(ch_params | {"username": "gate", "password": "gate-pw"}, tmp_path)
    settings.clickhouse.bootstrap_tables = True
    settings.kafka.bootstrap_topics = False
    shared_settings(settings)
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    app = create_app(settings=settings, metrics_manager=manager)

    with TestClient(app, raise_server_exceptions=False) as client:
        # ClickHouse answers the ping, so the schema alone holds readiness.
        assert _wait_for(
            lambda: f"{_REACHABLE_GAUGE} 1.0" in manager.metrics_text, _GAUGE_WAIT_SECONDS
        )
        ready = client.get("/readyz")

    assert ready.status_code == 503, ready.text


def test_a_server_that_stops_answering_leaves_the_pod_ready(
    stoppable_clickhouse, tmp_path, shared_settings
):
    ch_params, _stop = stoppable_clickhouse
    relay = _Relay((ch_params["host"], ch_params["port"]))
    settings = _engine_settings(ch_params | {"host": "127.0.0.1", "port": relay.port}, tmp_path)
    shared_settings(settings)
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    app = create_app(settings=settings, metrics_manager=manager)

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            assert _wait_for(
                lambda: f"{_REACHABLE_GAUGE} 1.0" in manager.metrics_text, _GAUGE_WAIT_SECONDS
            )
            assert client.get("/readyz").status_code == 200

            relay.silent.set()

            ready, ready_seconds = _timed(lambda: client.get("/readyz"))
            fell = _wait_for(
                lambda: f"{_REACHABLE_GAUGE} 0.0" in manager.metrics_text, _GAUGE_WAIT_SECONDS
            )
    finally:
        relay.close()

    assert ready.status_code == 200, ready.text
    assert ready_seconds < 1.0
    assert fell


def test_a_fresh_pod_is_not_ready_until_clickhouse_answers(
    late_clickhouse, tmp_path, shared_settings
):
    ch_params, start = late_clickhouse
    settings = _engine_settings(ch_params, tmp_path)
    # A fresh server: the connection's database is one the bootstrap has yet to create.
    settings.clickhouse.database = settings.clickhouse.data_database
    settings.clickhouse.bootstrap_tables = True
    settings.clickhouse.bootstrap_wait_seconds = 1.0
    settings.kafka.bootstrap_topics = False
    shared_settings(settings)
    app = create_app(settings=settings)
    raw = {"datasource": "clickhouse:default", "query": "SELECT 1"}

    with TestClient(app, raise_server_exceptions=False) as client:
        admin_on_its_own_password(app)
        _sign_in(client)
        down_ready = client.get("/readyz")
        down_raw, down_seconds = _timed(lambda: client.post("/api/v1/queries/raw", json=raw))

        start()

        came_up = _wait_for(lambda: client.get("/readyz").status_code == 200, _SCHEMA_WAIT_SECONDS)
        up_raw = client.post("/api/v1/queries/raw", json=raw)

    assert down_ready.status_code == 503
    assert down_raw.status_code == 503, down_raw.text
    assert down_seconds < _ANSWER_WITHIN_SECONDS
    assert came_up
    assert up_raw.status_code == 200, up_raw.text
