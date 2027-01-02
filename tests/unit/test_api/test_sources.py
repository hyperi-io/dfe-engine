"""Tests for sources router -- CRUD, pagination, search, sort, bulk."""

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from scalo.api import ProblemError

from dfe_engine.api.deps import _registries, get_source_registry
from dfe_engine.api.v1.sources import (
    BulkActionRequest,
    _finish_deletes,
    _raise_save_validation_http,
)
from dfe_engine.appmgmt import catalogue
from dfe_engine.auth.roles import RoleDefinition
from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.kafka.topics import TopicRemoveResult
from dfe_engine.settings import DFESettings
from dfe_engine.source.deployment import SchemaDeployResult, SourceDeploymentStore
from dfe_engine.source.registry import SourceValidationError
from dfe_engine.yaml_utils import YamlLimitError, YamlValueError


def _removed(seen: list[str], names: list[str]) -> TopicRemoveResult:
    """Record what a delete asked the broker to remove, and report it as done."""
    seen.extend(names)
    return TopicRemoveResult(removed=list(names))


def _record_deploy(settings: DFESettings, name: str) -> SourceDeploymentStore:
    """Give the stored source *name* an applied deploy record, and return the store it is in."""
    store = SourceDeploymentStore.from_settings(settings)
    source = _registries["source"].get_source(name)
    store.save_deploy(
        SchemaDeployResult(
            source_name=name,
            version=source.current,
            dry_run=False,
            applied=True,
            create_table=f"CREATE TABLE {name}",
        ),
        source,
    )
    assert store.load_deploy_document(name) is not None
    return store


class TestListSources:
    """GET /api/v1/sources"""

    def test_list_before_any_source_is_created(self, client: TestClient, admin_headers: dict):
        # Never empty: the engine seeds the landing table's own source on startup.
        resp = client.get("/api/v1/sources", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert [item["name"] for item in data["items"]] == ["main"]
        assert data["items"][0]["resource_type"] == "core"
        assert data["items"][0]["origin"] is None
        assert data["items"][0]["current_table_topic_type"] == "main"
        assert data["total_size"] == 1
        assert data["next_page_token"] is None

    def test_list_after_create(self, client: TestClient, admin_headers: dict, sample_source: dict):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.get("/api/v1/sources", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_size"] >= 1
        by_name = {item["name"]: item for item in data["items"]}
        assert "test-source" in by_name
        assert "objects" in data
        created = by_name["test-source"]
        assert created["versions"] == ["1.0.0"]
        assert created["current"] == "1.0.0"
        assert created["deployed_version"] is None
        # sample_source pins no meta_schema, so records share the landing table.
        assert created["current_table_topic_type"] == "main"
        assert by_name["main"]["current_table_topic_type"] == "main"

    def test_list_reports_own_when_a_meta_schema_is_pinned(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post(
            "/api/v1/sources",
            json={
                **sample_source,
                "source": "aws-own",
                "schema_config": {
                    "meta_schema": "meta/aws_cloudtrail",
                    "meta_schema_version": "1.0.0",
                },
            },
            headers=admin_headers,
        )
        resp = client.get("/api/v1/sources", headers=admin_headers)
        by_name = {item["name"]: item for item in resp.json()["items"]}
        assert by_name["aws-own"]["current_table_topic_type"] == "own"

    def test_list_table_topic_type_tracks_the_working_current_version(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        # Deployed 1.0.0 owns a table. Working current 2.0.0 dropped the meta schema.
        client.post(
            "/api/v1/sources",
            json={
                **sample_source,
                "source": "azure-drift",
                "schema_config": {
                    "meta_schema": "meta/azure",
                    "meta_schema_version": "1.0.0",
                },
            },
            headers=admin_headers,
        )
        registry = _registries["source"]
        registry.set_deployed_version("azure-drift", "1.0.0")
        registry.save_source(
            {
                "source": "azure-drift",
                "deployed_version": "1.0.0",
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date_time": "2026-01-01",
                        "match": sample_source["match"],
                        "schema": {
                            "meta_schema": "meta/azure",
                            "meta_schema_version": "1.0.0",
                        },
                    },
                    "2.0.0": {
                        "date_time": "2026-01-02",
                        "match": sample_source["match"],
                        "schema": {},
                    },
                },
            },
            created_by="test",
            description="e2e: current without meta schema",
        )

        resp = client.get("/api/v1/sources", headers=admin_headers)
        by_name = {item["name"]: item for item in resp.json()["items"]}
        assert by_name["azure-drift"]["current"] == "2.0.0"
        assert by_name["azure-drift"]["deployed_version"] == "1.0.0"
        assert by_name["azure-drift"]["current_table_topic_type"] == "main"

    def test_list_pagination(self, client: TestClient, admin_headers: dict):
        # Create 5 sources
        for i in range(5):
            client.post(
                "/api/v1/sources",
                json={
                    "source": f"src-{i}",
                    "enabled": True,
                    "match": {"field": "tags.collector.type", "value": f"src-{i}"},
                },
                headers=admin_headers,
            )

        # Six in total: the five above plus the seeded landing source.
        pages, token = [], None
        while len(pages) < 4:
            params = {"page_size": 2, **({"page_token": token} if token else {})}
            data = client.get("/api/v1/sources", params=params, headers=admin_headers).json()
            pages.append([item["name"] for item in data["items"]])
            token = data["next_page_token"]
            if token is None:
                break
        assert [len(page) for page in pages] == [2, 2, 2]
        assert data["total_size"] == 6
        assert len({name for page in pages for name in page}) == 6

    def test_list_negative_page_size_returns_422(self, client: TestClient, admin_headers: dict):
        resp = client.get("/api/v1/sources?page_size=-1", headers=admin_headers)
        assert resp.status_code == 422

    def test_list_search(self, client: TestClient, admin_headers: dict):
        client.post(
            "/api/v1/sources",
            json={
                "source": "windows-audit",
                "display_name": "Windows Audit Logs",
                "match": {"field": "tags.collector.type", "value": "windows-audit"},
            },
            headers=admin_headers,
        )
        client.post(
            "/api/v1/sources",
            json={
                "source": "linux-syslog",
                "display_name": "Linux Syslog",
                "match": {"field": "tags.collector.type", "value": "linux-syslog"},
            },
            headers=admin_headers,
        )

        resp = client.get("/api/v1/sources?search=windows", headers=admin_headers)
        data = resp.json()
        assert data["total_size"] == 1
        assert data["items"][0]["name"] == "windows-audit"

    def test_list_sort(self, client: TestClient, admin_headers: dict):
        for name in ["charlie", "alpha", "bravo"]:
            client.post(
                "/api/v1/sources",
                json={
                    "source": name,
                    "match": {"field": "tags.collector.type", "value": name},
                },
                headers=admin_headers,
            )

        resp = client.get("/api/v1/sources?order_by=source", headers=admin_headers)
        data = resp.json()
        names = [item["name"] for item in data["items"]]
        assert names[0] == "main"
        assert names[1:] == sorted(names[1:])

    def test_list_pins_main_first_regardless_of_sort(self, client: TestClient, admin_headers: dict):
        for name in ["zebra", "alpha"]:
            client.post(
                "/api/v1/sources",
                json={
                    "source": name,
                    "match": {"field": "tags.collector.type", "value": name},
                },
                headers=admin_headers,
            )

        resp = client.get("/api/v1/sources?order_by=source", headers=admin_headers)
        names = [item["name"] for item in resp.json()["items"]]
        assert names[0] == "main"
        assert names[1:] == sorted(names[1:])

    def test_list_object_tree_places_sources_at_root(self, client: TestClient, admin_headers: dict):
        client.post(
            "/api/v1/sources",
            json={
                "source": "aws-cloudtrail",
                "display_name": "AWS CloudTrail",
                "match": {"field": "tags.collector.type", "value": "aws-cloudtrail"},
            },
            headers=admin_headers,
        )
        client.post(
            "/api/v1/sources",
            json={
                "source": "dfe-alerts",
                "display_name": "DFE Alerts",
                "match": {"field": "tags.collector.type", "value": "dfe-alerts"},
            },
            headers=admin_headers,
        )
        resp = client.get("/api/v1/sources", headers=admin_headers)
        data = resp.json()
        root_names = {item["name"] for item in data["objects"]["items"]}
        assert "aws-cloudtrail" in root_names
        assert "dfe-alerts" in root_names
        assert data["objects"]["children"] == {}

        resp = client.get("/api/v1/sources")
        assert resp.status_code == 401

    def test_list_viewer_can_read(self, client: TestClient, viewer_headers: dict):
        resp = client.get("/api/v1/sources", headers=viewer_headers)
        assert resp.status_code == 200

    def test_list_enabled_false_returns_only_disabled(
        self, client: TestClient, admin_headers: dict
    ):
        client.post(
            "/api/v1/sources",
            json={
                "source": "enabled-only-src",
                "enabled": True,
                "match": {"field": "tags.collector.type", "value": "enabled-only-src"},
            },
            headers=admin_headers,
        )
        client.post(
            "/api/v1/sources",
            json={
                "source": "disabled-only-src",
                "enabled": False,
                "match": {"field": "tags.collector.type", "value": "disabled-only-src"},
            },
            headers=admin_headers,
        )
        resp = client.get("/api/v1/sources?enabled=false", headers=admin_headers)
        assert resp.status_code == 200
        names = [item["name"] for item in resp.json()["items"]]
        assert "disabled-only-src" in names
        assert "enabled-only-src" not in names


class TestSaveValidationHttpMapping:
    def test_generic_validation_error_is_422(self):
        with pytest.raises(ProblemError) as exc_info:
            _raise_save_validation_http(SourceValidationError("invalid source definition"))
        assert exc_info.value.status == 422
        assert exc_info.value.problem.code == "validation_error"


class TestCreateSource:
    """POST /api/v1/sources"""

    def test_create_success(self, client: TestClient, admin_headers: dict, sample_source: dict):
        resp = client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["source"] == "test-source"
        assert data["message"] == "created"
        assert data["current"] == "1.0.0"
        assert data["deployed_version"] is None
        assert data["versions"] == ["1.0.0"]

        get_resp = client.get("/api/v1/sources/test-source", headers=admin_headers)
        body = get_resp.json()
        assert body["current"] == "1.0.0"
        assert body["deployed_version"] is None
        assert "1.0.0" in body["versions"]

    def test_create_hyphenated_source_round_trips(self, client: TestClient, admin_headers: dict):
        """A hyphenated name has to survive creation, not just pass the pattern.

        The live regression this pins: the name validated, then the create path
        raised a raw pydantic error nothing caught and the caller got a 500.
        """
        resp = client.post(
            "/api/v1/sources",
            json={
                "source": "verify-syslog",
                "match": {"field": "tags.collector.type", "value": "verify-syslog"},
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["source"] == "verify-syslog"

        body = client.get("/api/v1/sources/verify-syslog", headers=admin_headers)
        assert body.status_code == 200, body.text
        assert body.json()["source"] == "verify-syslog"
        # Derived from the name, so the hyphen is the word separator.
        assert body.json()["display_name"] == "Verify Syslog"

        listed = client.get("/api/v1/sources", headers=admin_headers).json()
        assert "verify-syslog" in [item["name"] for item in listed["items"]]

    def test_create_underscore_source_is_422_naming_the_constraint(
        self, client: TestClient, admin_headers: dict
    ):
        """An illegal name is a validation error, never an unhandled 500."""
        resp = client.post(
            "/api/v1/sources",
            json={
                "source": "verify_syslog",
                "match": {"field": "tags.collector.type", "value": "verify_syslog"},
            },
            headers=admin_headers,
        )
        assert resp.status_code == 422, resp.text
        body = resp.json()
        assert body["code"] == "validation_error"
        assert "DNS-1123 label" in body["detail"]
        assert "use '-' instead of '_'" in body["detail"]

    def test_create_rejects_version_tree_in_body(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        resp = client.post(
            "/api/v1/sources",
            json={
                **sample_source,
                "versions": {"1.0.0": {"date_time": "2026-01-01", "schema": {}}},
            },
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_create_rejects_removed_2_1_sigma_key(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        """A 2.1 body with the removed 'sigma' key fails loudly (422), never a
        silent 200 that drops the mapping config."""
        resp = client.post(
            "/api/v1/sources",
            json={**sample_source, "sigma": {"taxonomy": "windows"}},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_create_duplicate(self, client: TestClient, admin_headers: dict, sample_source: dict):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        assert resp.status_code == 409

    def test_create_missing_source_field(self, client: TestClient, admin_headers: dict):
        resp = client.post(
            "/api/v1/sources",
            json={"display_name": "No Source Name"},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_create_viewer_forbidden(
        self, client: TestClient, viewer_headers: dict, sample_source: dict
    ):
        resp = client.post("/api/v1/sources", json=sample_source, headers=viewer_headers)
        assert resp.status_code == 403


class TestCreateOnATransportTheDeploymentLacks:
    """A source may name only what this deployment carries, and is told so at save."""

    @pytest.fixture(autouse=True)
    def _bus_deployment(self, monkeypatch, api_settings):
        # The save path reads the process-wide settings, so the deployment a
        # refusal is judged against is the one the app was built with.
        monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: api_settings)

    def test_direct_on_a_bus_deployment_is_refused_with_the_reason(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        # The loader consumes the topic on a bus deployment, so a direct source
        # would compile an endpoint nothing serves and its records would land
        # nowhere. Refusing at save is where the person who typed it can see it.
        resp = client.post(
            "/api/v1/sources",
            json={**sample_source, "transport": "direct"},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        body = resp.json()
        assert body["code"] == "validation_error"
        assert "asks for the direct transport" in body["detail"]
        assert "offers bus" in body["detail"]

    def test_the_transport_the_deployment_carries_still_saves(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        resp = client.post(
            "/api/v1/sources",
            json={**sample_source, "transport": "bus"},
            headers=admin_headers,
        )

        assert resp.status_code == 201, resp.text


class TestCreateNeedingAPerSourceAppOnDirect:
    """A gRPC deployment runs the receiver to loader path alone, and says so at save."""

    @pytest.fixture
    def deployment(self, monkeypatch, api_settings):
        monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: api_settings)

        def stand_on(default: str) -> None:
            api_settings.transport.bus_present = default == "bus"
            api_settings.transport.default = default

        return stand_on

    @pytest.mark.parametrize(
        ("default", "extra", "status"),
        [
            pytest.param("direct", {}, 201, id="direct-receiver-only"),
            pytest.param("direct", {"transform": {"engine": "vrl"}}, 422, id="direct-transform"),
            pytest.param(
                "direct",
                {
                    "fetcher": {"source_type": "okta", "topic": "own"},
                    "schema_config": {"meta_schema": "meta/syslog"},
                    "match": None,
                },
                422,
                id="direct-fetcher",
            ),
            pytest.param("bus", {"transform": {"engine": "vrl"}}, 201, id="bus-transform"),
            pytest.param(
                "bus",
                {
                    "fetcher": {"source_type": "okta", "topic": "own"},
                    "schema_config": {"meta_schema": "meta/syslog"},
                    "match": None,
                },
                201,
                id="bus-fetcher",
            ),
        ],
    )
    def test_a_source_is_saved_or_refused_by_whether_it_needs_its_own_app(
        self, client, admin_headers, sample_source, deployment, default, extra, status
    ):
        deployment(default)
        body = {k: v for k, v in {**sample_source, **extra}.items() if v is not None}

        resp = client.post("/api/v1/sources", json=body, headers=admin_headers)

        assert resp.status_code == status, resp.text
        if status == 422:
            assert resp.json()["code"] == "validation_error"
            assert (
                "Sources that need a per-source app (fetcher, transform)" in resp.json()["detail"]
            )


class TestArchiveWhereTheProfileDeploysNoArchiver:
    """``archive: true`` on a profile without an archiver would keep nothing, so save refuses it."""

    PROFILE = "single"

    @pytest.fixture(autouse=True)
    def _deployment(self, monkeypatch, api_settings):
        api_settings.deployment.profile = self.PROFILE
        monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: api_settings)

    @staticmethod
    def _offer_the_archiver_only_on_another_tier(monkeypatch) -> None:
        """Restrict the archiver in the catalogue, so the shipped manifest stays the assertion."""
        restricted = replace(catalogue.descriptor("dfe-archiver"), profiles=frozenset({"scale"}))
        monkeypatch.setitem(catalogue.APP_CATALOGUE, "dfe-archiver", restricted)

    @pytest.fixture
    def no_archiver_here(self, monkeypatch):
        self._offer_the_archiver_only_on_another_tier(monkeypatch)

    @pytest.mark.usefixtures("no_archiver_here")
    def test_an_archived_source_is_refused_naming_the_profile_and_the_archiver(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        resp = client.post(
            "/api/v1/sources", json={**sample_source, "archive": True}, headers=admin_headers
        )

        assert resp.status_code == 422, resp.text
        body = resp.json()
        assert body["code"] == "validation_error"
        assert f"the {self.PROFILE} profile does not deploy dfe-archiver" in body["detail"]
        assert client.get("/api/v1/sources/test-source", headers=admin_headers).status_code == 404

    @pytest.mark.usefixtures("no_archiver_here")
    def test_the_same_source_without_archive_still_saves(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        resp = client.post(
            "/api/v1/sources", json={**sample_source, "archive": False}, headers=admin_headers
        )

        assert resp.status_code == 201, resp.text

    def test_a_profile_that_runs_no_archiver_unasked_is_refused_on_the_shipped_manifest(
        self, client: TestClient, admin_headers: dict, sample_source: dict, api_settings
    ):
        api_settings.deployment.profile = "docker-slim"

        resp = client.post(
            "/api/v1/sources", json={**sample_source, "archive": True}, headers=admin_headers
        )

        assert resp.status_code == 422, resp.text
        assert "the docker-slim profile does not run dfe-archiver" in resp.json()["detail"]

    def test_a_profile_that_deploys_the_archiver_accepts_it(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        resp = client.post(
            "/api/v1/sources", json={**sample_source, "archive": True}, headers=admin_headers
        )

        assert resp.status_code == 201, resp.text

    def test_an_archived_source_stored_before_the_archiver_went_still_reads(
        self, client: TestClient, admin_headers: dict, sample_source: dict, monkeypatch
    ):
        saved = client.post(
            "/api/v1/sources", json={**sample_source, "archive": True}, headers=admin_headers
        )
        assert saved.status_code == 201, saved.text
        self._offer_the_archiver_only_on_another_tier(monkeypatch)

        read = client.get("/api/v1/sources/test-source", headers=admin_headers)
        flow = client.get("/api/v1/sources/test-source/flow", headers=admin_headers)

        assert read.status_code == 200, read.text
        assert read.json()["archive"] is True
        assert flow.status_code == 200, flow.text
        assert flow.json()["outputs"]["archive"] is True


class TestGetSource:
    """GET /api/v1/sources/{name}"""

    def test_get_existing(self, client: TestClient, admin_headers: dict, sample_source: dict):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.get("/api/v1/sources/test-source", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["source"] == "test-source"
        assert data["display_name"] == "Test Source"
        ver = data["versions"]["1.0.0"]
        assert ver["origin"] == "receiver"
        assert ver["source_build"] is None
        assert ver["source_deployment"] is None


class TestMainFlow:
    """The landing table's source: seeded by the engine, read but never written."""

    def test_main_is_seeded_and_read_like_any_other_source(
        self, client: TestClient, admin_headers: dict
    ):
        resp = client.get("/api/v1/sources/main", headers=admin_headers)

        assert resp.status_code == 200
        body = resp.json()
        assert body["source"] == "main"
        assert body["resource_type"] == "core"
        # No match and no fetcher: the loader sends records here when it has nowhere else.
        assert body["match"] is None
        assert body["origin"] is None
        assert body["versions"][body["current"]]["origin"] is None
        assert body["transform"] is None
        assert body["archive"] is False

    def test_create_by_the_landing_name_is_refused(self, client: TestClient, admin_headers: dict):
        resp = client.post(
            "/api/v1/sources",
            json={"source": "main", "match": {"field": "tags.collector.type", "value": "main"}},
            headers=admin_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict"
        stored = client.get("/api/v1/sources/main", headers=admin_headers).json()
        assert stored["resource_type"] == "core"
        assert stored["match"] is None

    def test_put_main_is_refused(self, client: TestClient, admin_headers: dict):
        resp = client.put(
            "/api/v1/sources/main",
            json={
                "match": {"field": "_source", "value": "main"},
                "description": "hijacked",
            },
            headers=admin_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict"
        assert "main" in resp.json()["detail"]
        stored = client.get("/api/v1/sources/main", headers=admin_headers).json()
        assert stored["description"] != "hijacked"

    def test_patch_main_is_refused(self, client: TestClient, admin_headers: dict):
        resp = client.patch("/api/v1/sources/main", json={"enabled": False}, headers=admin_headers)

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict"
        stored = client.get("/api/v1/sources/main", headers=admin_headers).json()
        assert stored["state"] == "active"

    def test_delete_main_is_refused(self, client: TestClient, admin_headers: dict):
        resp = client.delete("/api/v1/sources/main", headers=admin_headers)

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict"
        assert client.get("/api/v1/sources/main", headers=admin_headers).status_code == 200

    def test_bulk_delete_reports_main_as_failed_and_leaves_it(
        self, client: TestClient, admin_headers: dict
    ):
        client.post(
            "/api/v1/sources",
            json={"source": "spare", "match": {"field": "tags.collector.type", "value": "spare"}},
            headers=admin_headers,
        )

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "delete", "sources": ["main", "spare"]},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        # The refusal is per entry: the others in the same call still go.
        assert body["succeeded"] == ["spare"]
        assert [f["source"] for f in body["failed"]] == ["main"]
        # The same code the single-source DELETE answers with.
        assert body["failed"][0]["code"] == "conflict"
        assert "main" in body["failed"][0]["error"]
        assert client.get("/api/v1/sources/main", headers=admin_headers).status_code == 200

    def test_a_clone_of_main_is_refused(self, client: TestClient, admin_headers: dict):
        # A clone copies the body, which carries neither a match nor a fetcher.
        resp = client.post(
            "/api/v1/sources",
            json={"source": "main-copy", "description": "clone of the landing source"},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text

    def test_resource_type_in_a_write_body_is_refused(
        self, client: TestClient, admin_headers: dict
    ):
        resp = client.post(
            "/api/v1/sources",
            json={
                "source": "pretender",
                "resource_type": "core",
                "match": {"field": "_source", "value": "pretender"},
            },
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text

    def test_always_is_refused_on_any_other_source(self, client: TestClient, admin_headers: dict):
        resp = client.post(
            "/api/v1/sources",
            json={"source": "greedy", "match": {"field": "_source", "operator": "always"}},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert "reserved" in resp.json()["detail"]


class TestGetSourceFlow:
    """GET /api/v1/sources/{name}/flow -- what the console draws."""

    def test_a_receiver_source_reports_its_match_and_where_it_lands(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)

        body = client.get("/api/v1/sources/test-source/flow", headers=admin_headers).json()

        assert body["source"] == "test-source"
        assert body["origin"] == "receiver"
        assert body["input"] == "tags.collector.type equals test_source"
        assert body["transport"] == "bus"
        assert body["carrier"] == "kafka"
        assert body["transform"] is None
        assert body["outputs"] == {"loader": "test-source_land", "archive": False}
        assert body["table"] == "test-source"

    def test_the_landing_flow_names_what_reaches_it(self, client: TestClient, admin_headers: dict):
        body = client.get("/api/v1/sources/main/flow", headers=admin_headers).json()

        assert body["source"] == "main"
        assert body["origin"] is None
        # Nothing selects these records. They arrived on some other path and went unclaimed.
        assert body["input"] == "records the loader could not route elsewhere"
        assert body["outputs"]["loader"] == "main_land"

    def test_a_flow_that_cannot_run_answers_with_the_reason(
        self, client: TestClient, admin_headers: dict, app, sample_source: dict
    ):
        # The console shows this message beside the choice that was refused, so it
        # has to say which stage refused and why, not just that something failed.
        # A source outlives the deployment shape it was written under: this one
        # names the bus, and the broker is gone by the time the flow is read.
        client.post(
            "/api/v1/sources",
            json={**sample_source, "transport": "bus"},
            headers=admin_headers,
        )
        app.state.settings = app.state.settings.model_copy(
            update={
                "transport": app.state.settings.transport.model_copy(
                    update={"default": "direct", "bus_present": False}
                )
            }
        )

        resp = client.get("/api/v1/sources/test-source/flow", headers=admin_headers)

        assert resp.status_code == 422, resp.text
        assert "asks for the bus transport" in resp.json()["detail"]

    def test_reading_a_flow_needs_source_read(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)

        assert client.get("/api/v1/sources/test-source/flow").status_code == 401


class TestGetSourceVersion:
    """GET /api/v1/sources/{name}/versions/{version}"""

    def test_get_version_after_create(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.get(
            "/api/v1/sources/test-source/versions/1.0.0",
            headers=admin_headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["source"] == "test-source"
        assert body["selected"] == "1.0.0"
        assert body["current"] == "1.0.0"
        assert body["versions"] == ["1.0.0"]
        assert body["previous_deployed_versions"] == []
        assert body["current_table_topic_type"] == "main"
        assert body["version"]["schema"]["engine"] == "MergeTree"
        assert body["version"]["origin"] == "receiver"
        assert body["version"]["source_build"] is None
        assert body["version"]["source_deployment"] is None

    def test_an_external_transform_carries_its_connection_and_never_a_secret(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        external = {
            **sample_source,
            "transport": "bus",
            "transform": {"engine": "external", "credential_ref": "vault:kv/acme/kafka"},
        }
        created = client.post("/api/v1/sources", json=external, headers=admin_headers)
        assert created.status_code == 201, created.text

        version = client.get("/api/v1/sources/test-source/versions/1.0.0", headers=admin_headers)
        detail = client.get("/api/v1/sources/test-source", headers=admin_headers)

        for body in (version.json(), detail.json()):
            connection = body["connection"]
            assert connection["role"] == "transform"
            assert connection["reads"] == "test-source_land"
            assert connection["writes"] == "test-source_load"
            assert connection["consumer_group"] == "dfe-external-test-source"
            assert connection["credential_ref"] == "vault:kv/acme/kafka"

    def test_a_literal_credential_is_refused_at_save(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        external = {
            **sample_source,
            "transport": "bus",
            "transform": {"engine": "external", "credential_ref": "hunter2"},
        }

        resp = client.post("/api/v1/sources", json=external, headers=admin_headers)

        assert resp.status_code == 422
        assert "hunter2" not in client.get("/api/v1/sources", headers=admin_headers).text

    def test_get_version_reports_own_when_current_pins_meta_schema(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post(
            "/api/v1/sources",
            json={
                **sample_source,
                "schema_config": {
                    "meta_schema": "meta/aws_cloudtrail",
                    "meta_schema_version": "1.0.0",
                },
            },
            headers=admin_headers,
        )
        resp = client.get(
            "/api/v1/sources/test-source/versions/1.0.0",
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["current_table_topic_type"] == "own"

    def test_get_version_table_topic_type_tracks_working_current(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        # Selected 1.0.0 owns a table. Working current 2.0.0 does not.
        client.post(
            "/api/v1/sources",
            json={
                **sample_source,
                "schema_config": {
                    "meta_schema": "meta/azure",
                    "meta_schema_version": "1.0.0",
                },
            },
            headers=admin_headers,
        )
        registry = _registries["source"]
        registry.set_deployed_version("test-source", "1.0.0")
        registry.save_source(
            {
                "source": "test-source",
                "deployed_version": "1.0.0",
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date_time": "2026-01-01",
                        "match": sample_source["match"],
                        "schema": {
                            "meta_schema": "meta/azure",
                            "meta_schema_version": "1.0.0",
                        },
                    },
                    "2.0.0": {
                        "date_time": "2026-01-02",
                        "match": sample_source["match"],
                        "schema": {},
                    },
                },
            },
            created_by="test",
            description="current without meta schema",
        )

        resp = client.get(
            "/api/v1/sources/test-source/versions/1.0.0",
            headers=admin_headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["selected"] == "1.0.0"
        assert body["current"] == "2.0.0"
        assert body["current_table_topic_type"] == "main"

    def test_get_version_after_update_preserves_history(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        client.put(
            "/api/v1/sources/test-source",
            json={**sample_source, "description": "v2"},
            headers=admin_headers,
        )
        v1 = client.get(
            "/api/v1/sources/test-source/versions/1.0.0",
            headers=admin_headers,
        )
        assert v1.status_code == 200
        assert v1.json()["selected"] == "1.0.0"
        assert v1.json()["current"] == "1.0.0"
        assert v1.json()["description"] == "v2"

    def test_get_version_after_bump_worthy_update_appends_version(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        registry = _registries["source"]
        registry.set_deployed_version("test-source", "1.0.0")

        client.put(
            "/api/v1/sources/test-source",
            json={
                **sample_source,
                "schema": {
                    **sample_source["schema_config"],
                    "meta_schema_version": "2.0.0",
                },
            },
            headers=admin_headers,
        )
        v2 = client.get(
            "/api/v1/sources/test-source/versions/2.0.0",
            headers=admin_headers,
        )
        assert v2.status_code == 200
        assert v2.json()["current"] == "2.0.0"
        assert v2.json()["version"]["schema"]["meta_schema_version"] == "2.0.0"

    def test_get_version_not_found(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.get(
            "/api/v1/sources/test-source/versions/9.9.9",
            headers=admin_headers,
        )
        assert resp.status_code == 404

    def test_get_version_path_requires_version_segment(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.get("/api/v1/sources/test-source/versions", headers=admin_headers)
        assert resp.status_code == 404

    def test_get_version_includes_top_level_metadata(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        body = {
            **sample_source,
            "match": {"field": "ingest_type", "value": "test_ingest"},
            "transform": {"engine": "vector", "config_file": "/etc/vector/test.toml"},
        }
        client.post("/api/v1/sources", json=body, headers=admin_headers)
        resp = client.get(
            "/api/v1/sources/test-source/versions/1.0.0",
            headers=admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["display_name"] == sample_source["display_name"]
        assert data["deployed_version"] is None
        assert data["version"]["match"]["field"] == "ingest_type"
        assert data["version"]["transform"]["engine"] == "vector"


class TestUpdateSource:
    """PUT /api/v1/sources/{name}"""

    def test_update_success(self, client: TestClient, admin_headers: dict, sample_source: dict):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.put(
            "/api/v1/sources/test-source",
            json={**sample_source, "description": "Updated description"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        updated = resp.json()
        assert updated["message"] == "updated"
        assert updated["current"] == "1.0.0"
        assert updated["deployed_version"] is None
        assert updated["versions"] == ["1.0.0"]

        # Verify the update persisted
        get_resp = client.get("/api/v1/sources/test-source", headers=admin_headers)
        assert get_resp.json()["description"] == "Updated description"
        body = get_resp.json()
        assert "1.0.0" in body["versions"]
        assert "2.0.0" not in body["versions"]
        assert body["current"] == "1.0.0"
        assert body["versions"]["1.0.0"]["schema"]["engine"] == "MergeTree"

    @pytest.mark.parametrize(
        "schema_config",
        [
            pytest.param({"engine": "MergeTree"}, id="shared-table"),
            pytest.param(
                {"meta_schema": "meta/aws_cloudtrail", "meta_schema_version": "1.0.0"},
                id="own-table",
            ),
        ],
    )
    def test_a_deployed_save_that_omits_header_schema_and_views_keeps_them(
        self, client: TestClient, admin_headers: dict, sample_source: dict, schema_config: dict
    ):
        views = [{"standard": "sigma", "taxonomy": "windows"}]
        created = {**sample_source, "schema_config": schema_config, "views": views}
        assert (
            client.post("/api/v1/sources", json=created, headers=admin_headers).status_code == 201
        )
        _registries["source"].set_deployed_version("test-source", "1.0.0")

        resp = client.put(
            "/api/v1/sources/test-source",
            json={"description": "edited", "match": sample_source["match"]},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        body = client.get("/api/v1/sources/test-source", headers=admin_headers).json()
        assert list(body["versions"]) == ["1.0.0"]
        stored = body["versions"]["1.0.0"]
        assert stored["header"] == sample_source["header"]
        assert {k: stored["schema"][k] for k in schema_config} == schema_config
        assert [(v["standard"], v["taxonomy"]) for v in stored["views"]] == [("sigma", "windows")]
        assert body["description"] == "edited"

    def test_update_refuses_to_swap_origin(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.put(
            "/api/v1/sources/test-source",
            json={
                "source": "test-source",
                "fetcher": {"source_type": "okta", "topic": "own"},
            },
            headers=admin_headers,
        )
        assert resp.status_code == 422, resp.text
        assert "Cannot change source origin" in resp.json()["detail"]

    def test_update_refuses_to_clear_a_meta_schema(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post(
            "/api/v1/sources",
            json={
                **sample_source,
                "schema_config": {
                    "meta_schema": "meta/aws_cloudtrail",
                    "meta_schema_version": "1.0.0",
                },
            },
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/sources/test-source",
            json={**sample_source, "schema_config": {"engine": "MergeTree"}},
            headers=admin_headers,
        )
        assert resp.status_code == 422, resp.text
        assert "Cannot remove the meta schema" in resp.json()["detail"]

    def test_update_rejects_versions_payload(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.put(
            "/api/v1/sources/test-source",
            json={
                **sample_source,
                "versions": {"1.0.0": {"date_time": "2026-01-01", "schema": {}}},
            },
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_update_not_found_when_registry_raises_after_exists_check(
        self,
        monkeypatch,
        client: TestClient,
        admin_headers: dict,
        sample_source: dict,
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        registry = _registries["source"]
        from dfe_engine.source.registry import SourceNotFoundError

        def missing(*args, **kwargs):
            raise SourceNotFoundError("test-source")

        monkeypatch.setattr(registry, "update_source_from_write", missing)
        resp = client.put(
            "/api/v1/sources/test-source",
            json={**sample_source, "description": "gone"},
            headers=admin_headers,
        )
        assert resp.status_code == 404

    def test_update_match_conflict_returns_409(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        shared = {"field": "ingest_type", "value": "shared_value"}
        first = {
            **sample_source,
            "source": "source-alpha",
            "match": shared,
            "views": [],
        }
        second = {
            **sample_source,
            "source": "source-beta",
            "match": {"field": "ingest_type", "value": "other_value"},
            "views": [],
        }
        assert client.post("/api/v1/sources", json=first, headers=admin_headers).status_code == 201
        assert client.post("/api/v1/sources", json=second, headers=admin_headers).status_code == 201

        create_dup = client.post(
            "/api/v1/sources",
            json={**second, "source": "source-gamma", "match": shared},
            headers=admin_headers,
        )
        assert create_dup.status_code == 409
        dup_body = create_dup.json()
        assert dup_body["code"] == "match_conflict"
        assert dup_body["conflicting_source"] == "source-alpha"
        assert dup_body["source"] == "source-gamma"
        assert dup_body["field"] == "ingest_type"
        assert dup_body["value"] == "shared_value"
        assert "source-alpha" in dup_body["detail"]

        conflict_put = client.put(
            "/api/v1/sources/source-beta",
            json={**second, "match": shared},
            headers=admin_headers,
        )
        assert conflict_put.status_code == 409
        assert conflict_put.json()["code"] == "match_conflict"


class TestDeleteSource:
    """DELETE /api/v1/sources/{name}"""

    def test_delete_success(self, client: TestClient, admin_headers: dict, sample_source: dict):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.delete("/api/v1/sources/test-source", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "source": "test-source",
            "message": "deleted",
            "apps_synced": [],
            "apps_sync_error": None,
            "restart_required": [],
            "review_required": False,
            "pr_url": None,
            "review_branch": None,
        }

        # Verify it's gone
        get_resp = client.get("/api/v1/sources/test-source", headers=admin_headers)
        assert get_resp.status_code == 404

    def test_a_recreated_source_starts_with_no_deploy_history(
        self,
        client: TestClient,
        admin_headers: dict,
        api_settings: DFESettings,
        sample_source: dict,
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        store = _record_deploy(api_settings, "test-source")

        assert (
            client.delete("/api/v1/sources/test-source", headers=admin_headers).status_code == 200
        )
        recreated = client.post("/api/v1/sources", json=sample_source, headers=admin_headers)

        assert recreated.status_code == 201, recreated.text
        assert store.load_deploy_document("test-source") is None

    def test_delete_viewer_forbidden(
        self, client: TestClient, viewer_headers: dict, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.delete("/api/v1/sources/test-source", headers=viewer_headers)
        assert resp.status_code == 403

    def test_delete_takes_the_source_topics_with_it(
        self, client: TestClient, admin_headers: dict, app, sample_source: dict, monkeypatch
    ):
        # Left behind, the pair costs a partition assignment in every loader for a
        # source nothing can write to, and the loader keeps resolving the name.
        removed: list[str] = []
        monkeypatch.setattr(
            "dfe_engine.kafka.topics.remove_topics",
            lambda names, **kw: _removed(removed, names),
        )
        app.state.settings = app.state.settings.model_copy(
            update={"kafka": app.state.settings.kafka.model_copy(update={"ensure_topics": True})}
        )
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)

        assert (
            client.delete("/api/v1/sources/test-source", headers=admin_headers).status_code == 200
        )
        assert removed == ["test-source_land"]

    @pytest.mark.parametrize("source_type", ["aws", "org-a-private-type"])
    def test_a_caller_held_to_another_org_reads_none_of_a_fetcher_source(
        self, app, admin_headers: dict, sample_source: dict, monkeypatch, source_type: str
    ):
        client = TestClient(app)
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        stored = Path(app.state.settings.source.sources_dir) / "test-source.yaml"
        stored.write_text(
            "source: test-source\ncurrent: 1.0.0\nversions:\n  1.0.0:\n"
            "    date_time: '2026-01-01'\n"
            f"    fetcher: {{source_type: {source_type}, org: org-a, config: {{}}}}\n",
            encoding="utf-8",
        )
        _registries["source"]._require_store()._refresh_all()
        monkeypatch.setattr(
            "dfe_engine.api.v1.sources.held_source_orgs", lambda *_args, **_kwargs: {"org-b"}
        )

        resp = client.get("/api/v1/sources/test-source", headers=admin_headers)

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "org_not_granted"
        assert "org-a" not in resp.text

    @pytest.mark.parametrize("bulk", [False, True])
    def test_a_stored_source_that_no_longer_parses_is_named_and_deletes(
        self,
        client: TestClient,
        admin_headers: dict,
        app,
        sample_source: dict,
        monkeypatch,
        bulk: bool,
    ):
        removed: list[str] = []
        monkeypatch.setattr(
            "dfe_engine.kafka.topics.remove_topics",
            lambda names, **kw: _removed(removed, names),
        )
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        stored = Path(app.state.settings.source.sources_dir) / "test-source.yaml"
        stored.write_text("source: test-source\nstate: paused\n", encoding="utf-8")
        _registries["source"]._require_store()._refresh_all()

        for method, path in (("GET", ""), ("POST", "/build")):
            resp = client.request(
                method, f"/api/v1/sources/test-source{path}", headers=admin_headers
            )
            assert resp.status_code == 409, resp.text
            assert resp.json()["code"] == "conflict"
            assert "stored source 'test-source' can't be read: state: " in resp.json()["detail"]
            assert "paused" not in resp.text

        if bulk:
            resp = client.post(
                "/api/v1/sources/bulk",
                json={"action": "delete", "sources": ["test-source"]},
                headers=admin_headers,
            )
            assert resp.json()["succeeded"] == ["test-source"]
        else:
            resp = client.delete("/api/v1/sources/test-source", headers=admin_headers)
            assert "topics it had stay" in resp.json()["message"]
        assert resp.status_code == 200, resp.text
        assert not stored.exists()
        assert removed == []

    def test_bulk_delete_takes_each_source_topics_with_it(
        self, client: TestClient, admin_headers: dict, app, monkeypatch, audit_events
    ):
        removed: list[str] = []

        def remove(names: list[str], **_: object) -> TopicRemoveResult:
            result = _removed(removed, names)
            if names == ["bulk-y_land"]:
                return TopicRemoveResult(failed=[(names[0], "no broker answered")])
            return result

        monkeypatch.setattr("dfe_engine.kafka.topics.remove_topics", remove)
        app.state.settings = app.state.settings.model_copy(
            update={"kafka": app.state.settings.kafka.model_copy(update={"ensure_topics": True})}
        )
        for name in ("bulk-x", "bulk-y"):
            client.post(
                "/api/v1/sources",
                json={"source": name, "match": {"field": "tags.collector.type", "value": name}},
                headers=admin_headers,
            )

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "delete", "sources": ["bulk-x", "bulk-y"]},
            headers=admin_headers,
        )

        assert resp.status_code == 200
        assert removed == ["bulk-x_land", "bulk-y_land"]
        audited = {
            event["resource_name"]: event["details"]
            for event in audit_events
            if event["event"] == "resource.source.deleted"
        }
        assert audited == {
            "bulk-x": {"topics_removed": ["bulk-x_land"], "topics_failed": []},
            "bulk-y": {"topics_removed": [], "topics_failed": ["bulk-y_land"]},
        }


class TestPatchSourceEnabled:
    """PATCH /api/v1/sources/{name}"""

    def test_disable_and_enable(self, client: TestClient, admin_headers: dict, sample_source: dict):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)

        disable = client.patch(
            "/api/v1/sources/test-source",
            json={"enabled": False},
            headers=admin_headers,
        )
        assert disable.status_code == 200
        assert disable.json()["message"] == "disabled"
        assert (
            client.get("/api/v1/sources/test-source", headers=admin_headers).json()["enabled"]
            is False
        )

        enable = client.patch(
            "/api/v1/sources/test-source",
            json={"enabled": True},
            headers=admin_headers,
        )
        assert enable.status_code == 200
        assert enable.json()["message"] == "active"
        assert (
            client.get("/api/v1/sources/test-source", headers=admin_headers).json()["enabled"]
            is True
        )

    def test_patch_state_dormant(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.patch(
            "/api/v1/sources/test-source",
            json={"state": "dormant"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["message"] == "dormant"
        detail = client.get("/api/v1/sources/test-source", headers=admin_headers).json()
        assert detail["state"] == "dormant"
        assert detail["enabled"] is False  # compat accessor

    def test_patch_requires_state_or_enabled(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.patch(
            "/api/v1/sources/test-source",
            json={},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_idempotent_when_already_enabled(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.patch(
            "/api/v1/sources/test-source",
            json={"enabled": True},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["message"] == "active"

    def test_not_found(self, client: TestClient, admin_headers: dict):
        resp = client.patch(
            "/api/v1/sources/missing-src",
            json={"enabled": False},
            headers=admin_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_rejects_extra_fields(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.patch(
            "/api/v1/sources/test-source",
            json={"enabled": False, "description": "nope"},
            headers=admin_headers,
        )
        assert resp.status_code == 422


class TestBulkAction:
    """POST /api/v1/sources/bulk"""

    @pytest.mark.parametrize("granted", [True, False], ids=["granted", "missing"])
    @pytest.mark.parametrize(
        ("action", "method", "path", "body", "permission"),
        [
            ("enable", "PATCH", "", {"enabled": True}, "source:write"),
            ("disable", "PATCH", "", {"enabled": False}, "source:write"),
            ("dormant", "PATCH", "", {"enabled": False}, "source:write"),
            ("deploy", "POST", "/deploy?dry_run=true", None, "source:write"),
            ("delete", "DELETE", "", None, "source:delete"),
        ],
    )
    def test_each_action_needs_what_its_single_call_needs(
        self,
        client: TestClient,
        app,
        admin_headers: dict,
        viewer_headers: dict,
        action: str,
        method: str,
        path: str,
        body: dict | None,
        permission: str,
        granted: bool,
    ):
        for name in ("bulk-one", "bulk-two"):
            made = {"source": name, "match": {"field": "tags.collector.type", "value": name}}
            client.post("/api/v1/sources", json=made, headers=admin_headers)
        every = {"source:read", "source:write", "source:delete"}
        held = {"source:read", permission} if granted else every - {permission}
        app.state.role_config.roles["bulk-caller"] = RoleDefinition(
            description="the bulk caller", permissions=sorted(held)
        )
        app.state.group_store.update("dfe-viewers", roles=["bulk-caller"])

        bulk = client.post(
            "/api/v1/sources/bulk",
            json={"action": action, "sources": ["bulk-one"]},
            headers=viewer_headers,
        )
        single = client.request(
            method, f"/api/v1/sources/bulk-two{path}", json=body, headers=viewer_headers
        )

        assert ((bulk.status_code == 403), (single.status_code == 403)) == (not granted,) * 2, (
            bulk.text + single.text
        )
        there = client.get("/api/v1/sources/bulk-one", headers=admin_headers).status_code
        assert there == (404 if granted and action == "delete" else 200)

    @pytest.mark.parametrize(
        "damage",
        [
            UnreadableResourceError("governance/settings/compat.yaml: aliases: not a mapping"),
            YamlLimitError("compat.yaml: too deep"),
            YamlValueError("compat.yaml: ValueError, a value in it can't be built"),
        ],
        ids=["wrong-shape", "not-yaml", "bad-value"],
    )
    def test_an_entry_held_up_by_a_damaged_file_answers_as_its_single_call_does(
        self, client: TestClient, admin_headers: dict, monkeypatch, damage: Exception
    ):
        made = {"source": "bulk-one", "match": {"field": "tags.collector.type", "value": "one"}}
        client.post("/api/v1/sources", json=made, headers=admin_headers)

        def refuse(*_args, **_kwargs):
            raise damage

        monkeypatch.setattr(_registries["source"], "save_source", refuse)

        bulk = client.post(
            "/api/v1/sources/bulk",
            json={"action": "disable", "sources": ["bulk-one"]},
            headers=admin_headers,
        )
        single = client.patch(
            "/api/v1/sources/bulk-one", json={"enabled": False}, headers=admin_headers
        )

        (entry,) = bulk.json()["failed"]
        assert (entry["code"], entry["error"]) == (single.json()["code"], single.json()["detail"])
        assert entry["code"] == "file_unreadable"

    @pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "real"])
    @pytest.mark.parametrize("version", [None, "1.0.0"])
    def test_an_unreadable_source_fails_alone_and_the_rest_deploy(
        self,
        client: TestClient,
        app,
        admin_headers: dict,
        monkeypatch,
        version: str | None,
        dry_run: bool,
    ):
        ran: list[str] = []

        async def deployed(*, name, version, dry_run, **_kwargs):
            ran.append(name)
            return SchemaDeployResult(
                source_name=name,
                version=version or "1.0.0",
                dry_run=dry_run,
                applied=not dry_run,
                create_table="CREATE TABLE t",
            )

        monkeypatch.setattr("dfe_engine.api.v1.sources._execute_source_deploy", deployed)
        for name in ("bulk-good", "bulk-broken", "bulk-later"):
            made = {"source": name, "match": {"field": "tags.collector.type", "value": name}}
            client.post("/api/v1/sources", json=made, headers=admin_headers)
        stored = Path(app.state.settings.source.sources_dir) / "bulk-broken.yaml"
        stored.write_text("source: bulk-broken\nstate: paused\n", encoding="utf-8")
        _registries["source"]._require_store()._refresh_all()
        names = ("bulk-good", "bulk-broken", "bulk-later")

        resp = client.post(
            "/api/v1/sources/bulk",
            json={
                "action": "deploy",
                "dry_run": dry_run,
                "sources": [{"source": name, "version": version} for name in names],
            },
            headers=admin_headers,
        )
        enabled = client.post(
            "/api/v1/sources/bulk",
            json={"action": "enable", "sources": ["bulk-broken"]},
            headers=admin_headers,
        )

        assert resp.status_code == 202, resp.text
        assert [d["source"] for d in resp.json()["deployments"]] == ["bulk-good", "bulk-later"]
        for answer in (resp, enabled):
            (failed,) = answer.json()["failed"]
            assert (failed["source"], failed["code"]) == ("bulk-broken", "conflict")
            assert "can't be read" in failed["error"]
        for deployment in resp.json()["deployments"]:
            route = f"/api/v1/{deployment['operation']}"
            deadline = time.monotonic() + 10
            while not (task := client.get(route, headers=admin_headers).json())["done"]:
                assert time.monotonic() < deadline, task
            assert "error" not in task or task["error"] is None, task
        assert sorted(ran) == ["bulk-good", "bulk-later"]

    def test_a_full_task_list_is_reported_per_source(
        self, client: TestClient, app, admin_headers: dict, monkeypatch, audit_events
    ):
        names = ["bulk-one", "bulk-two", "bulk-three"]
        for name in names:
            made = {"source": name, "match": {"field": "tags.collector.type", "value": name}}
            client.post("/api/v1/sources", json=made, headers=admin_headers)
        monkeypatch.setattr(app.state.task_manager, "_max_active", 1)

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "deploy", "dry_run": True, "sources": names},
            headers=admin_headers,
        )

        assert resp.status_code == 202, resp.text
        (started,) = resp.json()["deployments"]
        assert started["source"] == "bulk-one"
        assert [(f["source"], f["code"]) for f in resp.json()["failed"]] == [
            ("bulk-two", "too_many_tasks"),
            ("bulk-three", "too_many_tasks"),
        ]
        (audit,) = [
            e for e in audit_events if e["event"] == "resource.schema.bulk_deploy_submitted"
        ]
        assert audit["details"]["operations"] == [started["operation"]]

    def test_bulk_delete(self, client: TestClient, admin_headers: dict):
        for name in ["bulk_a", "bulk_b", "bulk_c"]:
            client.post(
                "/api/v1/sources",
                json={
                    "source": name,
                    "match": {"field": "tags.collector.type", "value": name},
                },
                headers=admin_headers,
            )

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "delete", "sources": ["bulk_a", "bulk_c"]},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert set(data["succeeded"]) == {"bulk_a", "bulk_c"}
        assert data["failed"] == []

    def test_bulk_delete_clears_each_sources_deploy_history(
        self, client: TestClient, admin_headers: dict, api_settings: DFESettings
    ):
        stores = []
        for name in ["bulk-x", "bulk-y"]:
            client.post(
                "/api/v1/sources",
                json={"source": name, "match": {"field": "tags.collector.type", "value": name}},
                headers=admin_headers,
            )
            stores.append((name, _record_deploy(api_settings, name)))

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "delete", "sources": ["bulk-x", "bulk-y"]},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["failed"] == []
        for name, store in stores:
            assert store.load_deploy_document(name) is None

    def test_bulk_disable_and_enable(self, client: TestClient, admin_headers: dict):
        client.post(
            "/api/v1/sources",
            json={
                "source": "bulk-toggle",
                "match": {"field": "tags.collector.type", "value": "bulk-toggle"},
            },
            headers=admin_headers,
        )
        disable = client.post(
            "/api/v1/sources/bulk",
            json={"action": "disable", "sources": ["bulk-toggle"]},
            headers=admin_headers,
        )
        assert disable.status_code == 200
        assert disable.json()["succeeded"] == ["bulk-toggle"]
        assert (
            client.get("/api/v1/sources/bulk-toggle", headers=admin_headers).json()["enabled"]
            is False
        )

        enable = client.post(
            "/api/v1/sources/bulk",
            json={"action": "enable", "sources": ["bulk-toggle"]},
            headers=admin_headers,
        )
        assert enable.status_code == 200
        assert enable.json()["succeeded"] == ["bulk-toggle"]
        assert (
            client.get("/api/v1/sources/bulk-toggle", headers=admin_headers).json()["enabled"]
            is True
        )

    def test_bulk_invalid_action(self, client: TestClient, admin_headers: dict):
        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "nope", "sources": ["x"]},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize(
        ("action", "sources", "kept"),
        [
            ("delete", ["a", "a", "b", "a"], [("a", None), ("b", None)]),
            (
                "disable",
                [{"source": "a", "version": "v1"}, {"source": "a", "version": "v2"}],
                [("a", "v1")],
            ),
            (
                "deploy",
                [{"source": "a", "version": "v1"}, {"source": "a", "version": "v1"}],
                [("a", "v1")],
            ),
            ("deploy", ["a", "b", "a"], [("a", None), ("b", None)]),
            ("deploy", ["a"], [("a", None)]),
        ],
    )
    def test_a_source_named_twice_is_acted_on_once(self, action, sources, kept):
        request = BulkActionRequest(action=action, sources=sources)
        assert [(item.source, item.version) for item in request.sources] == kept

    @pytest.mark.parametrize(
        "sources",
        [
            [{"source": "a", "version": "v1"}, {"source": "a", "version": "v2"}],
            [{"source": "a"}, {"source": "a", "version": "v1"}],
            ["b", {"source": "a", "version": "v1"}, "a"],
        ],
    )
    def test_a_deploy_naming_one_source_at_two_versions_is_refused(self, sources):
        with pytest.raises(ValidationError, match="listed with two versions"):
            BulkActionRequest(action="deploy", sources=sources)

    @pytest.mark.parametrize("action", ["delete", "enable", "disable", "dormant"])
    def test_a_dry_run_of_an_action_other_than_deploy_writes_nothing(
        self, client: TestClient, admin_headers: dict, action: str
    ):
        client.post(
            "/api/v1/sources",
            json={"source": "kept", "match": {"field": "tags.collector.type", "value": "kept"}},
            headers=admin_headers,
        )
        before = client.get("/api/v1/sources/kept", headers=admin_headers).json()

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": action, "sources": ["kept"], "dry_run": True},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert client.get("/api/v1/sources/kept", headers=admin_headers).json() == before

    def test_a_duplicate_name_on_the_route_is_written_once(
        self, client: TestClient, admin_headers: dict
    ):
        client.post(
            "/api/v1/sources",
            json={
                "source": "bulk-dup",
                "match": {"field": "tags.collector.type", "value": "bulk-dup"},
            },
            headers=admin_headers,
        )
        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "disable", "sources": ["bulk-dup", "bulk-dup", "bulk-dup"]},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["succeeded"] == ["bulk-dup"]
        assert resp.json()["failed"] == []

        refused = client.post(
            "/api/v1/sources/bulk",
            json={
                "action": "deploy",
                "sources": [
                    {"source": "bulk-dup", "version": "v1"},
                    {"source": "bulk-dup", "version": "v2"},
                ],
            },
            headers=admin_headers,
        )
        assert refused.status_code == 422
        assert "listed with two versions" in refused.text


class TestBulkDeploy:
    """POST /api/v1/sources/bulk with action=deploy"""

    def test_submits_one_task_per_source(
        self, client: TestClient, admin_headers: dict, app, monkeypatch
    ):
        from dfe_engine.api.v1 import sources as sources_api
        from dfe_engine.source.deployment import SchemaDeployResult

        for name in ("deploy-a", "deploy-b"):
            client.post(
                "/api/v1/sources",
                json={
                    "source": name,
                    "match": {"field": "tags.collector.type", "value": name},
                    "schema": {"engine": "MergeTree"},
                },
                headers=admin_headers,
            )

        async def _fake_deploy(*, name, version, dry_run, **_kwargs):
            return SchemaDeployResult(
                source_name=name,
                version=version or "1.0.0",
                dry_run=dry_run,
                applied=not dry_run,
                create_table="CREATE TABLE t",
                views={},
                validation_errors=[],
            )

        monkeypatch.setattr(sources_api, "_execute_source_deploy", _fake_deploy)

        resp = client.post(
            "/api/v1/sources/bulk",
            json={
                "action": "deploy",
                "sources": ["deploy-a", {"source": "deploy-b", "version": "1.0.0"}],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 202, resp.text
        body = resp.json()
        assert body["action"] == "deploy"
        assert set(body["succeeded"]) == {"deploy-a", "deploy-b"}
        assert body["failed"] == []
        assert {row["source"] for row in body["deployments"]} == {"deploy-a", "deploy-b"}
        assert all(row["kind"] == "source:deploy" for row in body["deployments"])
        assert len({row["operation"] for row in body["deployments"]}) == 2

        for row in body["deployments"]:
            task = app.state.task_manager.get(row["operation"].removeprefix("operations/"))
            assert task is not None
            assert task.kind == "source:deploy"

    def test_refuses_missing_source_and_version(
        self, client: TestClient, admin_headers: dict, sample_source: dict
    ):
        client.post("/api/v1/sources", json=sample_source, headers=admin_headers)
        resp = client.post(
            "/api/v1/sources/bulk",
            json={
                "action": "deploy",
                "sources": [
                    "missing-source",
                    {"source": sample_source["source"], "version": "9.9.9"},
                ],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 202
        body = resp.json()
        assert body["deployments"] == []
        assert body["succeeded"] == []
        by_source = {row["source"]: row for row in body["failed"]}
        assert by_source["missing-source"]["code"] == "not_found"
        assert by_source[sample_source["source"]]["code"] == "not_found"
        assert "9.9.9" in by_source[sample_source["source"]]["error"]


class TestSeedSources:
    """POST /api/v1/sources/seed"""

    def test_seed(self, client: TestClient, admin_headers: dict):
        resp = client.post("/api/v1/sources/seed", headers=admin_headers)
        assert resp.status_code == 200
        assert "seeded" in resp.json()


class TestDeployReportsWhyItCouldNotBuild:
    """A schema the deploy cannot LOAD is the caller's fault, not the server's.

    `SchemaBuildError` was mapped to a 400 and `SchemaLoadError` was not, so a
    source pinned to a derived-schema version that no longer exists answered
    `500 internal_error` while the engine's own log named the missing version.
    """

    def test_a_schema_that_cannot_be_loaded_answers_400_with_the_reason(
        self,
        client: TestClient,
        admin_headers: dict,
        sample_source: dict,
        monkeypatch,
    ):
        from dfe_engine.schema.schema_loader import SchemaLoadError

        client.post(
            "/api/v1/sources",
            json={**sample_source, "schema": {"meta_schema": "meta/beats/filebeat"}},
            headers=admin_headers,
        )

        def _raise(*args, **kwargs):
            raise SchemaLoadError("Version '1.0.0' not found in derived/accept/gone.yaml")

        monkeypatch.setattr(
            "dfe_engine.schema.schema_builder_v2.SchemaBuilderV2.build_for_source_version",
            _raise,
        )
        resp = client.post(
            f"/api/v1/sources/{sample_source['source']}/deploy",
            headers=admin_headers,
        )

        assert resp.status_code == 400, resp.text
        assert "not found" in resp.json()["detail"]

    def test_a_meta_schema_that_does_not_exist_answers_400_on_the_real_path(
        self, client, admin_headers, sample_source
    ):
        """The same refusal, driven rather than injected.

        The faked version above patches the builder, so it proves the deploy
        route's handler. This one proves an absent meta_schema actually reaches
        it: `schema_builder_v2.py:373` re-raises a SchemaLoadError as
        SchemaBuildError, and the handler at `api/v1/sources.py:1394` catches
        both, so only a real load shows which class arrives.
        """
        client.post(
            "/api/v1/sources",
            json={**sample_source, "schema": {"meta_schema": "meta/beats/nosuchthing"}},
            headers=admin_headers,
        )

        resp = client.post(
            f"/api/v1/sources/{sample_source['source']}/deploy",
            headers=admin_headers,
        )

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "build_error"

    @pytest.mark.parametrize(
        ("method", "path", "target", "code"),
        [
            (
                "get",
                "columns",
                "dfe_engine.schema.schema_builder_v2.SchemaBuilderV2.load_columns_for_source_version",
                "schema_error",
            ),
            ("post", "build", "dfe_engine.api.v1.sources.ensure_build_artifact", "build_error"),
            ("post", "plan", "dfe_engine.api.v1.sources.run_source_build", "build_error"),
            (
                "post",
                "deploy",
                "dfe_engine.schema.schema_builder_v2.SchemaBuilderV2.build_for_source_version",
                "build_error",
            ),
            (
                "post",
                "deploy?dry_run=true",
                "dfe_engine.schema.schema_builder_v2.SchemaBuilderV2.build_for_source_version",
                "build_error",
            ),
        ],
    )
    def test_a_profile_type_the_registry_does_not_know_answers_400(
        self, client, admin_headers, sample_source, monkeypatch, method, path, target, code
    ):
        from dfe_engine.source.type_registry import UnknownPrimitiveError

        client.post(
            "/api/v1/sources",
            json={**sample_source, "schema": {"meta_schema": "meta/beats/filebeat"}},
            headers=admin_headers,
        )

        def _raise(*args, **kwargs):
            raise UnknownPrimitiveError("Unknown primitive 'nosuchtype'")

        monkeypatch.setattr(target, _raise)
        resp = getattr(client, method)(
            f"/api/v1/sources/{sample_source['source']}/{path}", headers=admin_headers
        )

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == code
        assert "nosuchtype" in resp.json()["detail"]


@pytest.mark.parametrize("record", ["source-builds", "source-deploys"])
def test_a_damaged_record_still_reads_and_stops_a_deploy_before_ddl(
    client, admin_headers, api_settings, record
):
    schema = {"meta_schema": "meta/aws_cloudtrail", "meta_schema_version": "1.0.0"}
    match = {"field": "tags.collector.type", "value": "torn"}
    made = {"source": "torn", "match": match, "schema_config": schema}
    client.post("/api/v1/sources", json=made, headers=admin_headers)
    store = SourceDeploymentStore.from_settings(api_settings)
    root = store.builds_dir if record == "source-builds" else store.deploys_dir
    (root / "torn.yaml").write_text("source: [", encoding="utf-8")
    version = client.get("/api/v1/sources/torn", headers=admin_headers).json()["current"]

    for path in ("/api/v1/sources/torn", f"/api/v1/sources/torn/versions/{version}"):
        assert client.get(path, headers=admin_headers).status_code == 200
    if record == "source-deploys":
        deploy = client.post("/api/v1/sources/torn/deploy?dry_run=false", headers=admin_headers)
        assert deploy.status_code == 409, deploy.text
        assert deploy.json()["code"] == "file_unreadable"


def test_a_delete_answers_when_its_records_cannot_be_cleared(client, admin_headers, api_settings):
    made = {"source": "stuck", "match": {"field": "tags.collector.type", "value": "stuck"}}
    client.post("/api/v1/sources", json=made, headers=admin_headers)
    store = SourceDeploymentStore.from_settings(api_settings)
    # A directory where the deploy record goes makes the write of it fail.
    (store.deploys_dir / "stuck.yaml").mkdir()

    resp = client.delete("/api/v1/sources/stuck", headers=admin_headers)

    assert resp.status_code < 300, resp.text


def test_a_record_no_source_can_own_does_not_stop_the_clean_up(client, app, api_settings):
    store = SourceDeploymentStore.from_settings(api_settings)
    (store.deploys_dir / "web_old.yaml").write_text("source: web_old\n", encoding="utf-8")

    left = asyncio.run(
        _finish_deletes(SimpleNamespace(app=app), get_source_registry(), api_settings, ["web_old"])  # ty: ignore[invalid-argument-type]
    )

    assert left == ["web_old"]
