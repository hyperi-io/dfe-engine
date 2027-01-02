#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_core_source_deploy.py
#  Purpose:      A deploy that could not be recorded is refused before ClickHouse is touched
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Deploying an engine-owned source is refused before any DDL is applied.

A deploy records the version it applied, and recording it on a core source is
refused. The route used to apply the DDL, fence the table and ensure the topics
first, so the 409 arrived after the table existed. The shipped landing definition
carries no schema, which hides this behind a 404. These tests give it one.
"""

import copy

import pytest
from fastapi.testclient import TestClient

from dfe_engine.source.core_sources import LANDING_SOURCE_FILE, SOURCES_SUBDIR
from dfe_engine.yaml_utils import yaml_dump
from tests.support.core_sources import LANDING_DEFINITION


@pytest.fixture
def landing_with_schema(api_settings) -> None:
    """The landing definition with a schema on its current version, seeded at startup."""
    definition = copy.deepcopy(LANDING_DEFINITION)
    current = definition["current"]
    definition["versions"][current]["schema"] = {"meta_schema": "meta/beats/filebeat"}
    path = f"{api_settings.schemas.schemas_dir}/{SOURCES_SUBDIR}/{LANDING_SOURCE_FILE}"
    yaml_dump(definition, path)


@pytest.fixture
def core_client(landing_with_schema, client: TestClient) -> TestClient:
    return client


def _no_clickhouse(*args, **kwargs):
    raise AssertionError("the deploy reached ClickHouse")


class TestCoreSourceDeploy:
    def test_the_deploy_is_refused_before_clickhouse(
        self, core_client: TestClient, admin_headers: dict, monkeypatch
    ):
        monkeypatch.setattr(
            "dfe_engine.clickhouse.clickhouse_manager.ClickHouseManager.get_instance",
            _no_clickhouse,
        )

        resp = core_client.post("/api/v1/sources/main/deploy", headers=admin_headers)

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict"
        assert "main" in resp.json()["detail"]

    def test_a_dry_run_goes_on_to_the_build(self, core_client: TestClient, admin_headers: dict):
        # The tmp schemas tree holds no meta schema, so a dry run that got past the
        # core check stops at the build instead.
        resp = core_client.post(
            "/api/v1/sources/main/deploy", params={"dry_run": "true"}, headers=admin_headers
        )

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "build_error"


@pytest.fixture
def source_without_its_map(api_settings) -> str:
    """A stored source with a view over a field map that is no longer there."""
    yaml_dump(
        {
            "source": "viewed",
            "match": {"field": "tags.collector.type", "value": "viewed"},
            "current": "1.0.0",
            "versions": {
                "1.0.0": {
                    "date_time": "2026-01-01",
                    "schema": {"meta_schema": "meta/syslog"},
                    "views": [{"standard": "acme"}],
                }
            },
        },
        f"{api_settings.source.sources_dir}/viewed.yaml",
    )
    return "viewed"


@pytest.mark.parametrize("dry_run", ["true", "false"])
def test_a_source_that_would_not_save_is_refused_before_clickhouse(
    source_without_its_map, client: TestClient, admin_headers: dict, monkeypatch, dry_run
):
    monkeypatch.setattr(
        "dfe_engine.clickhouse.clickhouse_manager.ClickHouseManager.get_instance", _no_clickhouse
    )

    resp = client.post(
        f"/api/v1/sources/{source_without_its_map}/deploy",
        params={"dry_run": dry_run},
        headers=admin_headers,
    )

    assert (resp.status_code, resp.json()["code"]) == (422, "validation_error"), resp.text
    assert "'acme'" in resp.json()["detail"]
