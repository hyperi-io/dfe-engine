#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_tasks.py
#  Purpose:      Tests for tasks REST API and Phase 3 routers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for Phase 3 operational routers: tasks, hunts, queries, pipeline."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from common.hunt_files import store_rule_file


class TestTasksRouter:
    """GET/POST /api/v1/operations endpoints."""

    def test_list_empty(self, client, admin_headers):
        resp = client.get("/api/v1/operations", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["items"] == []

    def test_get_nonexistent_returns_404(self, client, admin_headers):
        resp = client.get("/api/v1/operations/nonexistent-id", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_list_filtered_by_kind_empty(self, client, admin_headers):
        resp = client.get("/api/v1/operations?kind=hunt:execute", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["items"] == []


@pytest.mark.usefixtures("customer_orgs")
class TestHuntsRouter:
    """GET/POST /api/v1/hunts endpoints."""

    @pytest.fixture(autouse=True)
    def _stored_rules(self, client, api_settings):
        for name in (
            "alpha_rule",
            "beta_rule",
            "win_account_a_common_activities",
            "other_rule",
            "r",
        ):
            store_rule_file(Path(api_settings.hunts.rules_dir), name)

    def test_status_no_engine(self, client, admin_headers):
        """Returns running=False when hunt engine is not configured."""
        resp = client.get("/api/v1/hunts/status", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["running"] is False
        assert data["hunt_count"] == 0

    def test_list_empty_registry(self, client, admin_headers):
        """Returns empty paginated list when no hunt configs exist."""
        resp = client.get("/api/v1/hunts", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["items"] == []
        assert data["total_size"] == 0

    def test_list_search_and_pagination(self, client, admin_headers):
        payload_a = {
            "name": "alpha_hunt",
            "display_name": "Alpha Windows Hunt",
            "cron": "* * * * *",
            "global_target_table_name": "logs_alerts",
            "global_source_table_name": "logs_nxlog",
            "customers": ["org_a"],
            "rules": ["alpha_rule"],
        }
        payload_b = {
            "name": "beta_hunt",
            "display_name": "Beta Linux Hunt",
            "cron": "* * * * *",
            "global_target_table_name": "logs_alerts",
            "global_source_table_name": "logs_nxlog",
            "customers": ["org_b"],
            "rules": ["beta_rule"],
        }
        assert (
            client.post("/api/v1/hunts", json=payload_a, headers=admin_headers).status_code == 201
        )
        assert (
            client.post("/api/v1/hunts", json=payload_b, headers=admin_headers).status_code == 201
        )

        search = client.get(
            "/api/v1/hunts",
            params={"search": "windows"},
            headers=admin_headers,
        )
        assert search.status_code == 200
        assert search.json()["total_size"] == 1
        assert search.json()["items"][0]["name"] == "alpha_hunt"

        page = client.get(
            "/api/v1/hunts",
            params={"page_size": 1, "order_by": "name"},
            headers=admin_headers,
        )
        assert page.status_code == 200
        body = page.json()
        assert body["total_size"] == 2
        assert len(body["items"]) == 1
        assert body["items"][0]["name"] == "alpha_hunt"
        assert body["next_page_token"]

        client.delete("/api/v1/hunts/alpha_hunt", headers=admin_headers)
        client.delete("/api/v1/hunts/beta_hunt", headers=admin_headers)

    def test_create_get_update_delete_hunt(self, client, admin_headers):
        payload = {
            "name": "api_test_hunt",
            "display_name": "API Test Hunt",
            "cron": "* * * * *",
            "global_target_table_name": "logs_alerts",
            "global_source_table_name": "logs_nxlog",
            "customers": ["test-org"],
            "rules": ["win_account_a_common_activities"],
        }
        create = client.post("/api/v1/hunts", json=payload, headers=admin_headers)
        assert create.status_code == 201
        body = create.json()
        assert body["name"] == "api_test_hunt"
        assert body["display_name"] == "API Test Hunt"

        detail = client.get("/api/v1/hunts/api_test_hunt", headers=admin_headers)
        assert detail.status_code == 200
        assert detail.json()["rules"][0]["rule_name"] == "win_account_a_common_activities"

        listed = client.get("/api/v1/hunts", headers=admin_headers)
        assert listed.status_code == 200
        ids = [h["name"] for h in listed.json()["items"]]
        assert "api_test_hunt" in ids

        update_payload = {
            "display_name": "API Test Hunt Updated",
            "cron": "*/5 * * * *",
            "global_target_table_name": "logs_alerts",
            "global_source_table_name": "logs_nxlog",
            "customers": ["test-org"],
            "rules": ["other_rule"],
        }
        updated = client.put(
            "/api/v1/hunts/api_test_hunt",
            json=update_payload,
            headers=admin_headers,
        )
        assert updated.status_code == 200
        assert updated.json()["display_name"] == "API Test Hunt Updated"

        deleted = client.delete("/api/v1/hunts/api_test_hunt", headers=admin_headers)
        assert deleted.status_code == 204

        missing = client.get("/api/v1/hunts/api_test_hunt", headers=admin_headers)
        assert missing.status_code == 404

    def test_create_duplicate_returns_409(self, client, admin_headers):
        payload = {
            "name": "dup_hunt",
            "cron": "* * * * *",
            "global_target_table_name": "t",
            "global_source_table_name": "s",
            "customers": ["c"],
            "rules": ["r"],
        }
        assert client.post("/api/v1/hunts", json=payload, headers=admin_headers).status_code == 201
        dup = client.post("/api/v1/hunts", json=payload, headers=admin_headers)
        assert dup.status_code == 409
        client.delete("/api/v1/hunts/dup_hunt", headers=admin_headers)

    def test_create_duplicate_name_case_insensitive_returns_409(self, client, admin_headers):
        first = {
            "name": "MyHunt",
            "cron": "* * * * *",
            "global_target_table_name": "t",
            "global_source_table_name": "s",
            "customers": ["c"],
            "rules": ["r"],
        }
        assert client.post("/api/v1/hunts", json=first, headers=admin_headers).status_code == 201
        second = {**first, "name": "myhunt"}
        dup = client.post("/api/v1/hunts", json=second, headers=admin_headers)
        assert dup.status_code == 409
        client.delete("/api/v1/hunts/MyHunt", headers=admin_headers)

    def test_create_default_display_name_when_omitted(self, client, admin_headers):
        payload = {
            "name": "api_test_hunt",
            "cron": "* * * * *",
            "global_target_table_name": "logs_alerts",
            "global_source_table_name": "logs_nxlog",
            "customers": ["c"],
            "rules": ["r"],
        }
        resp = client.post("/api/v1/hunts", json=payload, headers=admin_headers)
        assert resp.status_code == 201
        assert resp.json()["display_name"] == "Api test hunt"
        client.delete("/api/v1/hunts/api_test_hunt", headers=admin_headers)

    def test_create_invalid_hunt_name_returns_422(self, client, admin_headers):
        payload = {
            "name": "bad/id",
            "display_name": "Bad",
            "cron": "* * * * *",
            "global_target_table_name": "t",
            "customers": ["c"],
            "rules": ["r"],
        }
        resp = client.post("/api/v1/hunts", json=payload, headers=admin_headers)
        assert resp.status_code == 422

    def test_viewer_cannot_create_hunt(self, client, viewer_headers):
        payload = {
            "name": "viewer_hunt",
            "display_name": "Viewer",
            "cron": "* * * * *",
            "global_target_table_name": "t",
            "customers": ["c"],
            "rules": ["r"],
        }
        resp = client.post("/api/v1/hunts", json=payload, headers=viewer_headers)
        assert resp.status_code == 403

    def test_trigger_nonexistent_hunt_returns_404(self, client, admin_headers):
        """Queueing a run for a hunt that does not exist returns 404.

        The hunt is validated before anything is written, so a missing hunt never
        reaches the coordination tables.
        """
        resp = client.post(
            "/api/v1/hunts/test-hunt/run",
            json={"customer": "test-org"},
            headers=admin_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_requires_auth(self, client):
        """Endpoints require authentication when auth is enabled."""
        resp = client.get("/api/v1/hunts/status")
        assert resp.status_code == 401


class TestQueriesRouter:
    """GET/POST /api/v1/queries endpoints."""

    def test_views_not_configured_returns_503(self, client, admin_headers):
        """Returns 503 while the restricted reader has no password to connect with."""
        resp = client.get("/api/v1/queries/views", headers=admin_headers)
        assert resp.status_code == 503
        assert resp.json()["code"] == "reader_unprovisioned"

    def test_namespaces_not_configured_returns_503(self, client, admin_headers):
        resp = client.get("/api/v1/queries/views/namespaces", headers=admin_headers)
        assert resp.status_code == 503

    def test_get_view_not_configured_returns_503(self, client, admin_headers):
        resp = client.get("/api/v1/queries/views/analytics/user_activity", headers=admin_headers)
        assert resp.status_code == 503

    def test_execute_view_not_configured_returns_503(self, client, admin_headers):
        resp = client.post(
            "/api/v1/queries/views/analytics/test/execute",
            json={"params": {}},
            headers=admin_headers,
        )
        assert resp.status_code == 503

    def test_raw_query_invalid_datasource(self, client, admin_headers):
        resp = client.post(
            "/api/v1/queries/raw",
            json={
                "datasource": "nonexistent:default",
                "query": "test",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_datasource"


class TestPipelineRouter:
    """GET/POST /api/v1/pipeline endpoints."""

    def test_list_templates(self, client, admin_headers):
        """Returns list (possibly empty) without error."""
        resp = client.get("/api/v1/pipeline/templates", headers=admin_headers)
        assert resp.status_code == 200
        assert isinstance(resp.json()["items"], list)

    def test_build_returns_202(self, client, admin_headers):
        """A build answers 202 and the operation to poll at Location."""
        resp = client.post(
            "/api/v1/pipeline/build",
            json={"build_core": False},
            headers=admin_headers,
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["name"].startswith("operations/")
        assert resp.headers["location"] == f"/api/v1/{data['name']}"

        detail = None
        for _ in range(20):
            detail = client.get(resp.headers["location"], headers=admin_headers)
            if detail.status_code == 200:
                break
            time.sleep(0.05)
        assert detail is not None, "no response"
        assert detail.status_code == 200, detail.text
        assert detail.json()["metadata"]["kind"] == "pipeline:build"

    @pytest.mark.parametrize(
        "steer",
        [
            {"config_path": "/etc/passwd"},
            {"output_path": "/tmp/dfe-escape"},
            {"config_path": "../../dfe_package.yaml", "output_path": "../../out"},
        ],
    )
    def test_build_rejects_caller_chosen_paths(self, client, admin_headers, steer):
        """The package and output paths are engine config, never the request's."""
        resp = client.post(
            "/api/v1/pipeline/build",
            json={"build_core": False, **steer},
            headers=admin_headers,
        )
        assert resp.status_code == 422, resp.text
