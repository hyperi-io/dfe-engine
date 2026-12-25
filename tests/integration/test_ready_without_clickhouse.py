#  Project:      dfe-engine
#  File:         tests/integration/test_ready_without_clickhouse.py
#  Purpose:      A ready pod stays in the Service when its real ClickHouse stops
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""ClickHouse gates the first ready alone, proved by stopping a real server under the engine."""

import time
import uuid

import pytest
from fastapi.testclient import TestClient
from scalo.metrics import create_metrics

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.settings import ClickHouseResilienceSettings
from tests.support.accounts import admin_on_its_own_password
from tests.support.engine_stack import ADMIN_PASSWORD, api_settings

pytestmark = pytest.mark.integration

_INTERACTIVE_SECONDS = 2.0
# Far past the interactive budget and far short of the data-plane one below.
_ANSWER_WITHIN_SECONDS = 20.0
_DATA_PLANE_SECONDS = 60.0
_REACHABLE_GAUGE = "api_clickhouse_reachable"


def _sign_in(client: TestClient) -> dict[str, str]:
    resp = client.post("/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _timed_get(client: TestClient, path: str, headers: dict[str, str]):
    started = time.monotonic()
    resp = client.get(path, headers=headers)
    return resp, time.monotonic() - started


def test_a_ready_pod_stays_ready_and_answers_when_clickhouse_stops(
    stoppable_clickhouse, tmp_path, monkeypatch
):
    ch_params, stop = stoppable_clickhouse
    settings = api_settings(
        ch_params=ch_params,
        database=f"dfe_ready_{uuid.uuid4().hex[:8]}",
        tmp_path=tmp_path,
    )
    settings.clickhouse.interactive_budget_seconds = _INTERACTIVE_SECONDS
    settings.clickhouse.resilience = ClickHouseResilienceSettings(
        budget_seconds=_DATA_PLANE_SECONDS
    )
    # The shared ClickHouse manager reads the global settings, where the suite's budget is 50 ms.
    monkeypatch.setattr("dfe_engine.settings._settings", settings)
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    ClickHouseManager.reset_instance()
    app = create_app(settings=settings, metrics_manager=manager)

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            admin_on_its_own_password(app)
            assert client.get("/readyz").status_code == 200

            stop()

            ready = client.get("/readyz")
            headers = _sign_in(client)
            status, status_seconds = _timed_get(
                client, "/api/v1/apps/dfe-loader/main/status", headers
            )
            metrics, metrics_seconds = _timed_get(
                client, "/api/v1/apps/dfe-loader/main/metrics", headers
            )
            exposition = manager.metrics_text
    finally:
        _registries.clear()
        ClickHouseManager.reset_instance()

    assert ready.status_code == 200, ready.text
    assert status.status_code == 200, status.text
    assert status.json()["telemetry_unavailable"]
    assert status_seconds < _ANSWER_WITHIN_SECONDS
    assert metrics.status_code == 503, metrics.text
    assert metrics_seconds < _ANSWER_WITHIN_SECONDS
    assert f"{_REACHABLE_GAUGE} 0.0" in exposition


def test_a_fresh_pod_is_not_ready_until_clickhouse_answers(stoppable_clickhouse, tmp_path):
    ch_params, stop = stoppable_clickhouse
    settings = api_settings(
        ch_params=ch_params,
        database=f"dfe_ready_{uuid.uuid4().hex[:8]}",
        tmp_path=tmp_path,
    )
    settings.clickhouse.resilience = ClickHouseResilienceSettings(budget_seconds=1.0)
    stop()
    ClickHouseManager.reset_instance()
    app = create_app(settings=settings)

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            assert client.get("/readyz").status_code == 503
    finally:
        _registries.clear()
        ClickHouseManager.reset_instance()
