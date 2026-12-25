#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_console_read_posts.py
#  Purpose:      The POSTs that only read answer quickly with ClickHouse gone
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Each read-only POST carries the console budget, and answers 503 within it."""

import time
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries
from dfe_engine.api.middleware.console_reads import (
    read_under_budget,
    read_under_budget_on_dry_run,
)
from dfe_engine.api.v1 import apps, queries, rules, rulesV2, schemas, sources
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.settings import ClickHouseResilienceSettings
from tests.support.accounts import admin_on_its_own_password
from tests.support.engine_stack import ADMIN_PASSWORD, api_settings

_NO_CLICKHOUSE = {
    "host": "127.0.0.1",
    "port": 1,
    "username": "default",
    "password": "",
    "secure": False,
}
_BUDGET = 2.0


@pytest.mark.parametrize(
    ("router", "path", "dependency"),
    [
        (apps.router, "/{service}/{instance}/files/{set_name}/dry-run", read_under_budget),
        (queries.router, "/views/{label:path}/execute", read_under_budget),
        (queries.router, "/raw", read_under_budget),
        (sources.router, "/{name}/plan", read_under_budget),
        (rules.router, "/validate", read_under_budget),
        (rules.router, "/preview", read_under_budget),
        (rules.router, "/from-hyperdx/validate", read_under_budget),
        (rulesV2.router, "/validate", read_under_budget),
        (rulesV2.router, "/preview", read_under_budget),
        (rulesV2.router, "/run", read_under_budget),
        (schemas.router, "/{source_name}/promote-field", read_under_budget_on_dry_run),
    ],
    ids=[
        "dry-run",
        "view",
        "raw",
        "plan",
        "validate",
        "preview",
        "search-validate",
        "validate-v2",
        "preview-v2",
        "run-v2",
        "promote-field",
    ],
)
def test_a_post_that_only_reads_takes_the_console_budget(router, path, dependency) -> None:
    [route] = [
        r
        for r in router.routes
        if isinstance(r, APIRoute) and "POST" in r.methods and r.path == router.prefix + path
    ]

    assert dependency in [d.dependency for d in route.dependencies]


@pytest.fixture
def client(tmp_path, monkeypatch):
    settings = api_settings(ch_params=_NO_CLICKHOUSE, database="dfe", tmp_path=tmp_path)
    settings.clickhouse.interactive_budget_seconds = _BUDGET
    settings.clickhouse.resilience = ClickHouseResilienceSettings(budget_seconds=60.0)
    settings.query_views.restricted_password = "reader-pw"
    # The shared ClickHouse manager reads the global settings.
    monkeypatch.setattr("dfe_engine.settings._settings", settings)
    ClickHouseManager.reset_instance()
    app = create_app(settings=settings)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            admin_on_its_own_password(app)
            login = client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": ADMIN_PASSWORD},
            )
            client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
            yield client
    finally:
        _registries.clear()
        ClickHouseManager.reset_instance()


_POSTS: list[tuple[str, dict[str, Any]]] = [
    ("/api/v1/queries/raw", {"datasource": "clickhouse:default", "query": "SELECT 1"}),
    ("/api/v1/queries/views/anything/execute", {}),
    ("/api/v1/rules/validate", {"sql": "SELECT * FROM reads"}),
]


def test_a_get_that_reads_clickhouse_takes_the_budget_too(client) -> None:
    started = time.monotonic()

    response = client.get("/api/v1/repository/preferences")

    assert time.monotonic() - started < _BUDGET + 3.0
    assert response.status_code == 503, response.text
    assert response.json()["code"] == "service_unavailable"


def test_each_post_that_reaches_clickhouse_answers_503_inside_the_budget(client) -> None:
    answers = []
    for path, body in _POSTS:
        started = time.monotonic()
        response = client.post(path, json=body)
        answers.append((path, response.status_code, time.monotonic() - started < _BUDGET + 3.0))

    # validate has sqlglot to fall back on, so it answers where the others give 503.
    assert answers == [(path, 200 if "validate" in path else 503, True) for path, _ in _POSTS]
