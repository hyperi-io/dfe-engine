#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_json_promotion.py
#  Purpose:      Tests for the JSON field promotion API endpoints
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Endpoint tests for ``/schemas/{source}/json-paths`` and ``/promote-field``.

Promotions here pass an explicit ``data_type`` so ClickHouse discovery is
skipped entirely -- the ClickHouse dependency is overridden with a guard client
that fails if any query is issued. The discovery SQL itself is covered by the
testcontainers integration test (no mocked database behaviour here).
"""

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from dulwich.object_store import tree_lookup_path
from dulwich.objects import Blob, Commit
from dulwich.repo import Repo
from fastapi.testclient import TestClient

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries, get_clickhouse_client
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.schema.core_schema import landing_table_name
from dfe_engine.schema.registry import SchemaRegistry
from dfe_engine.settings import (
    APISettings,
    AuthSettings,
    ClickHouseSettings,
    DFESettings,
    LocalAuthSettings,
    SchemasSettings,
    ServicesSettings,
    SourceSettings,
)
from dfe_engine.source.models import Source, SourceHeader, SourceSchema, SourceVersion
from dfe_engine.source.registry import SourceValidationError
from dfe_engine.yaml_utils import yaml_dump, yaml_load_string
from tests.support.accounts import admin_on_its_own_password, session_token
from tests.support.core_sources import write_landing_definition

PROMO_SOURCE = "promo-source"
NOMETA_SOURCE = "nometa-source"
VERSIONED_SOURCE = "versioned-src"
CORE_SOURCE = "core-source"
SCHEMA_PATH = "meta/promo"
CORE_SCHEMA_PATH = "meta/core_tpl"
CORE_FORK_PATH = "meta/core-source_core_tpl"


class _NoCallClient:
    """ClickHouse stand-in that fails loudly if a query is attempted."""

    def execute(self, *args: object, **kwargs: object):
        raise AssertionError("ClickHouse must not be queried on an explicit-data_type path")

    query = execute


class _DiscoveryClient:
    """ClickHouse stand-in returning canned discovery rows. Records each query."""

    def __init__(
        self,
        discover_rows: list[tuple[str, str]] | None = None,
        *,
        existing_tables: set[tuple[str, str]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._discover_rows = discover_rows or [("user.id", "Int64")]
        self._existing_tables = existing_tables or set()

    def execute(self, sql: str, parameters: dict | None = None):
        self.calls.append((sql, parameters or {}))
        if "system.tables" in sql:
            db = (parameters or {}).get("db")
            tbl = (parameters or {}).get("tbl")
            return (
                [(1,)]
                if db is not None and tbl is not None and (db, tbl) in self._existing_tables
                else []
            )
        if "JSONDynamicPathsWithTypes" in sql:
            return self._discover_rows
        return []

    def query(self, sql: str, parameters: dict | None = None):
        return SimpleNamespace(result_rows=self.execute(sql, parameters))


class _SampleClient:
    """ClickHouse stand-in returning canned sample rows. Records each query."""

    def __init__(
        self,
        columns: list[str] | None = None,
        rows: list[tuple] | None = None,
        *,
        existing_tables: set[tuple[str, str]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._columns = columns or ["_json"]
        self._rows = rows or [({"user": {"id": 1}},)]
        self._existing_tables = existing_tables or set()

    def execute(self, sql: str, parameters: dict | None = None):
        self.calls.append((sql, parameters or {}))
        if "system.tables" in sql:
            db = (parameters or {}).get("db")
            tbl = (parameters or {}).get("tbl")
            return (
                [(1,)]
                if db is not None and tbl is not None and (db, tbl) in self._existing_tables
                else []
            )
        return []

    def query(self, sql: str, parameters: dict | None = None):
        return SimpleNamespace(result_rows=self.execute(sql, parameters))

    def query_rows(self, sql: str, parameters: dict | None = None):
        self.calls.append((sql, parameters or {}))
        return self._columns, self._rows


def make_api_settings(tmp_path: Path) -> DFESettings:
    """DFESettings wired with a seeded meta-schema and two sources."""
    schemas_root = tmp_path / "schemas"
    (schemas_root / "meta").mkdir(parents=True)
    yaml_dump(
        {
            "current": "1.0.0",
            "versions": {
                "1.0.0": {
                    "date": "2026-01-01",
                    "type": "model",
                    "summary": "init",
                    "columns": [
                        {"name": "_json", "type": "json", "expr": "@captured: raw_payload as JSON"},
                        {
                            "name": "cloud_trail_event_tls_details_cipher_suite",
                            "type": "string",
                            "expr": "@source: CloudTrailEvent.tlsDetails.cipherSuite",
                            "_field_type": "promoted",
                        },
                    ],
                }
            },
        },
        schemas_root / "meta" / "promo.yaml",
    )
    yaml_dump(
        {
            "resource_type": "core",
            "current": "1.0.0",
            "versions": {
                "1.0.0": {
                    "date": "2026-01-01",
                    "type": "model",
                    "summary": "core template",
                    "columns": [
                        {"name": "_json", "type": "json", "expr": "@captured: raw_payload as JSON"},
                    ],
                }
            },
        },
        schemas_root / "meta" / "core_tpl.yaml",
    )
    # Stands in for the image-baked schema seed, so startup seeds the landing source.
    write_landing_definition(schemas_dir=schemas_root)

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    yaml_dump(
        {
            "source": PROMO_SOURCE,
            "display_name": "Promo Source",
            "enabled": True,
            "match": {"field": "_json.tags.collector.type", "value": PROMO_SOURCE},
            "header": {"type": "timeseries", "version": "1.0.0"},
            "schema_config": {"meta_schema": "meta/promo.yaml", "engine": "MergeTree"},
        },
        sources_dir / f"{PROMO_SOURCE}.yaml",
    )
    yaml_dump(
        {
            "source": NOMETA_SOURCE,
            "display_name": "No Meta Source",
            "enabled": True,
            "match": {"field": "_json.tags.collector.type", "value": NOMETA_SOURCE},
            "header": {"type": "timeseries", "version": "1.0.0"},
            "schema_config": {"engine": "MergeTree"},
        },
        sources_dir / f"{NOMETA_SOURCE}.yaml",
    )
    yaml_dump(
        {
            "source": CORE_SOURCE,
            "display_name": "Core Schema Source",
            "enabled": True,
            "match": {"field": "_json.tags.collector.type", "value": CORE_SOURCE},
            "header": {"type": "timeseries", "version": "1.0.0"},
            "schema_config": {
                "meta_schema": "meta/core_tpl.yaml",
                "meta_schema_version": "1.0.0",
                "engine": "MergeTree",
            },
        },
        sources_dir / f"{CORE_SOURCE}.yaml",
    )
    # Multi-version source: v1 lands in the catch-all (no meta_schema), v2 owns
    # its own table (has a meta_schema). Current is v2.
    yaml_dump(
        {
            "source": VERSIONED_SOURCE,
            "display_name": "Versioned Source",
            "enabled": True,
            "match": {"field": "_json.tags.collector.type", "value": VERSIONED_SOURCE},
            "current": "2.0.0",
            "deployed_version": "2.0.0",
            "versions": {
                "1.0.0": {"date_time": "2026-01-01"},
                "2.0.0": {
                    "date_time": "2026-01-02",
                    "header": {"type": "timeseries", "version": "1.0.0"},
                    "schema": {"meta_schema": "meta/promo.yaml", "engine": "MergeTree"},
                },
            },
        },
        sources_dir / f"{VERSIONED_SOURCE}.yaml",
    )

    services_dir = tmp_path / "services"
    services_dir.mkdir()
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()

    return DFESettings(
        config_dir=str(tmp_path),
        schemas=SchemasSettings(schemas_dir=str(schemas_root)),
        source=SourceSettings(sources_dir=str(sources_dir)),
        services=ServicesSettings(config_yaml_dir=str(services_dir)),
        auth=AuthSettings(
            enabled=True,
            auth_dir=str(auth_dir),
            # Production posture refuses to start on the shipped admin password.
            local=LocalAuthSettings(admin_password="test-admin-pw"),
        ),
        api=APISettings(jwt_secret="test-secret-key-for-json-promotion"),
    )


@pytest.fixture
def settings(tmp_path: Path) -> DFESettings:
    return make_api_settings(tmp_path)


@pytest.fixture
def app(settings: DFESettings):
    application = create_app(settings)
    application.dependency_overrides[get_clickhouse_client] = lambda: _NoCallClient()
    try:
        yield application
    finally:
        _registries.clear()


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as c:
        admin_on_its_own_password(app)
        yield c


@pytest.fixture
def admin_headers(app, client: TestClient, settings: DFESettings) -> dict[str, str]:
    token = session_token(app, settings, {"sub": "admin", "org_id": "test-org", "roles": ["admin"]})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def viewer_headers(app, client: TestClient, settings: DFESettings) -> dict[str, str]:
    """A session of an account that holds no group, so no write."""
    if app.state.account_store.get("viewer") is None:
        app.state.account_store.create("viewer", "viewer-pw-4901")
    token = session_token(
        app, settings, {"sub": "viewer", "org_id": "test-org", "roles": ["infra_viewer"]}
    )
    return {"Authorization": f"Bearer {token}"}


def _promote(client: TestClient, headers: dict[str, str], body: dict, **params):
    return client.post(
        f"/api/v1/schemas/{PROMO_SOURCE}/promote-field",
        json=body,
        headers=headers,
        params=params,
    )


def _schema_versions(
    client: TestClient,
    headers: dict[str, str],
    version: str,
    *,
    schema: str = SCHEMA_PATH,
) -> list[str]:
    resp = client.get(
        f"/api/v1/schemas/definitions/{schema}/versions/columns",
        params={"version": version},
        headers=headers,
    )
    return resp.json()["versions"]


class TestDiscoverJsonPaths:
    def test_requires_auth(self, client: TestClient):
        resp = client.get(f"/api/v1/schemas/{PROMO_SOURCE}/json-paths")
        assert resp.status_code == 401

    def test_unknown_source_404(self, client: TestClient, admin_headers):
        resp = client.get("/api/v1/schemas/ghost/json-paths", headers=admin_headers)
        assert resp.status_code == 404

    def test_no_meta_schema_discovers_against_catchall(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        landing = landing_table_name()
        ch = _DiscoveryClient([("user.id", "Int64")])
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        resp = client.get(f"/api/v1/schemas/{NOMETA_SOURCE}/json-paths", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        # No meta_schema -> discovery runs against the catch-all landing table.
        assert body["table"] == f"{db}.{landing}"
        # The version the answer was computed from, so a caller can tell an empty
        # `paths` list apart from one read off a version behind `current` (#512).
        assert body["version"]
        path0 = body["paths"][0]
        assert path0["path"] == "user.id"
        # Ready-to-send column the editor posts to the create-version endpoint
        # verbatim -- no client-side ClickHouse type mapping.
        assert path0["column"]["name"] == "user_id"
        assert path0["column"]["type"] == "integer"
        assert path0["column"]["expr"] == "@source: user.id"
        assert path0["column"]["_field_type"] == "promoted"
        # Rows restricted to this source via its match rule.
        sql, params = ch.calls[0]
        assert f"FROM `{db}`.`{landing}`" in sql
        assert "WHERE toString(_json.`tags.collector.type`) = {match_value:String}" in sql
        assert params["match_value"] == NOMETA_SOURCE

    def test_the_app_s_database_and_the_manifest_s_landing_table_are_queried(
        self, app, client, admin_headers
    ):
        app.state.settings.clickhouse.data_database = "tenant_data"
        landing = landing_table_name()
        ch = _DiscoveryClient()
        app.dependency_overrides[get_clickhouse_client] = lambda: ch

        resp = client.get(f"/api/v1/schemas/{NOMETA_SOURCE}/json-paths", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["table"] == f"tenant_data.{landing}"
        assert f"FROM `tenant_data`.`{landing}`" in ch.calls[0][0]

    def test_default_version_with_meta_schema_uses_own_table(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        ch = _DiscoveryClient(existing_tables={(db, VERSIONED_SOURCE)})
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        # VERSIONED_SOURCE current is v2.0.0, which has a meta_schema.
        resp = client.get(f"/api/v1/schemas/{VERSIONED_SOURCE}/json-paths", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["table"] == f"{db}.{VERSIONED_SOURCE}"
        sql, _params = next((sql, p) for sql, p in ch.calls if "JSONDynamicPathsWithTypes" in sql)
        assert f"FROM `{db}`.`{VERSIONED_SOURCE}`" in sql
        assert "WHERE" not in sql  # owns its table -> no match filter

    def test_version_param_selects_catchall_version(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        landing = landing_table_name()
        ch = _DiscoveryClient()
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        # v1.0.0 has no meta_schema -> catch-all landing table.
        resp = client.get(
            f"/api/v1/schemas/{VERSIONED_SOURCE}/json-paths",
            params={"version": "1.0.0"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["table"] == f"{db}.{landing}"
        sql, params = ch.calls[0]
        assert f"FROM `{db}`.`{landing}`" in sql
        assert params["match_value"] == VERSIONED_SOURCE

    def test_unknown_version_404(self, client: TestClient, admin_headers):
        resp = client.get(
            f"/api/v1/schemas/{VERSIONED_SOURCE}/json-paths",
            params={"version": "9.9.9"},
            headers=admin_headers,
        )
        assert resp.status_code == 404


class TestSchemaColumns:
    """The success path of GET /columns, which only a source with a meta_schema reaches."""

    def test_meta_schema_is_reached_through_effective_schema(self):
        """A SourceVersion holds its meta_schema nested, never as its own attribute.

        Reading it directly raised an AttributeError that the endpoint returned as a
        bare 500, and no test reached that line because every existing case 404s on
        a source with no schema first.
        """
        version = SourceVersion(
            date_time="2026-09-22",
            header=SourceHeader(),
            schema_config=SourceSchema(meta_schema="meta/promo.yaml"),
        )

        assert version.effective_schema().meta_schema == "meta/promo.yaml"
        with pytest.raises(AttributeError):
            _ = version.meta_schema  # ty: ignore[missing-attribute]  # the missing attribute is the point of the test

    def test_a_version_with_no_schema_still_answers(self):
        """effective_schema() defaults, so the caller never has to None-check it."""
        assert (
            SourceVersion(date_time="2026-09-22", header=SourceHeader())
            .effective_schema()
            .meta_schema
            is None
        )

    def test_a_source_without_one_is_refused_before_the_meta_schema_is_read(
        self, client, admin_headers
    ):
        resp = client.get(f"/api/v1/schemas/{NOMETA_SOURCE}/columns", headers=admin_headers)

        assert resp.status_code == 404
        assert resp.json()["code"] == "no_schema"


class TestSampleRows:
    def test_requires_auth(self, client: TestClient):
        resp = client.get(f"/api/v1/schemas/{PROMO_SOURCE}/sample-rows")
        assert resp.status_code == 401

    def test_unknown_source_404(self, client: TestClient, admin_headers):
        resp = client.get("/api/v1/schemas/ghost/sample-rows", headers=admin_headers)
        assert resp.status_code == 404

    def test_no_meta_schema_filters_by_match(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        landing = landing_table_name()
        ch = _SampleClient(columns=["_json"], rows=[({"user": {"id": 1}},)])
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        resp = client.get(f"/api/v1/schemas/{NOMETA_SOURCE}/sample-rows", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        # No meta_schema -> sample the catch-all landing table, scoped by match.
        assert body["table"] == f"{db}.{landing}"
        assert body["match_field"] == "_json.tags.collector.type"
        assert body["match_value"] == NOMETA_SOURCE
        assert body["columns"] == ["_json"]
        assert body["rows"] == [{"_json": {"user": {"id": 1}}}]
        assert body["promoted"] == []
        sql, params = ch.calls[0]
        assert f"FROM `{db}`.`{landing}`" in sql
        assert "WHERE toString(_json.`tags.collector.type`) = {match_value:String}" in sql
        assert params["match_value"] == NOMETA_SOURCE

    def test_sample_rows_lists_promoted_meta_schema_fields(self, app, client, admin_headers):
        ch = _SampleClient()
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        resp = client.get(f"/api/v1/schemas/{PROMO_SOURCE}/sample-rows", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["promoted"] == [
            {
                "name": "cloud_trail_event_tls_details_cipher_suite",
                "key": "_json.CloudTrailEvent.tlsDetails.cipherSuite",
            }
        ]

    def test_meta_schema_undeployed_samples_landing(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        landing = landing_table_name()
        ch = _SampleClient(existing_tables={(db, PROMO_SOURCE)})
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        resp = client.get(f"/api/v1/schemas/{PROMO_SOURCE}/sample-rows", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["table"] == f"{db}.{landing}"
        assert body["match_value"] == PROMO_SOURCE
        sql, _params = next(
            (sql, p) for sql, p in ch.calls if sql.strip().upper().startswith("SELECT *")
        )
        assert f"FROM `{db}`.`{landing}`" in sql

    def test_meta_schema_version_samples_whole_table(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        ch = _SampleClient(existing_tables={(db, VERSIONED_SOURCE)})
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        # VERSIONED_SOURCE current is v2.0.0, which owns its own table.
        resp = client.get(f"/api/v1/schemas/{VERSIONED_SOURCE}/sample-rows", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["table"] == f"{db}.{VERSIONED_SOURCE}"
        assert body["match_field"] is None
        assert body["match_value"] is None
        sql, _params = next(
            (sql, p) for sql, p in ch.calls if sql.strip().upper().startswith("SELECT *")
        )
        assert f"FROM `{db}`.`{VERSIONED_SOURCE}`" in sql
        assert "WHERE" not in sql

    def test_limit_param_is_passed_through(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        ch = _SampleClient(existing_tables={(db, VERSIONED_SOURCE)})
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        resp = client.get(
            f"/api/v1/schemas/{VERSIONED_SOURCE}/sample-rows",
            params={"limit": 5},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        _sql, params = next(
            (sql, p) for sql, p in ch.calls if sql.strip().upper().startswith("SELECT *")
        )
        assert params["limit"] == 5

    def test_limit_out_of_range_422(self, client: TestClient, admin_headers):
        resp = client.get(
            f"/api/v1/schemas/{VERSIONED_SOURCE}/sample-rows",
            params={"limit": 0},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_unknown_version_404(self, client: TestClient, admin_headers):
        resp = client.get(
            f"/api/v1/schemas/{VERSIONED_SOURCE}/sample-rows",
            params={"version": "9.9.9"},
            headers=admin_headers,
        )
        assert resp.status_code == 404

    def test_a_beats_any_group_samples_rows_matching_either_field(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        landing = landing_table_name()
        _registries["source"].save_source(
            Source.model_validate(
                {
                    "source": "cisco-asa-beats",
                    "match": {
                        "any": [
                            {
                                "field": "data_stream.dataset",
                                "operator": "equals",
                                "value": "cisco_asa.log",
                            },
                            {
                                "field": "event.dataset",
                                "operator": "equals",
                                "value": "cisco_asa.log",
                            },
                        ]
                    },
                }
            )
        )
        filebeat_row = {"event": {"dataset": "cisco_asa.log"}}
        ch = _SampleClient(columns=["_json"], rows=[(filebeat_row,)])
        app.dependency_overrides[get_clickhouse_client] = lambda: ch

        resp = client.get("/api/v1/schemas/cisco-asa-beats/sample-rows", headers=admin_headers)

        assert resp.status_code == 200
        body = resp.json()
        assert body["table"] == f"{db}.{landing}"
        assert body["match_field"] is None
        assert body["match_value"] is None
        assert body["match_operator"] is None
        assert body["match_any"] == [
            {"field": "data_stream.dataset", "operator": "equals", "value": "cisco_asa.log"},
            {"field": "event.dataset", "operator": "equals", "value": "cisco_asa.log"},
        ]
        assert body["rows"] == [{"_json": filebeat_row}]
        sql, params = next(
            (sql, p) for sql, p in ch.calls if sql.strip().upper().startswith("SELECT *")
        )
        # One OR of the two field tests, each value bound by its own parameter.
        assert ") OR (" in sql
        assert "`data_stream.dataset`" in sql
        assert "`event.dataset`" in sql
        assert "cisco_asa.log" not in sql
        assert params["match_value_0"] == "cisco_asa.log"
        assert params["match_value_1"] == "cisco_asa.log"

    @pytest.mark.parametrize(
        ("origin", "expected"),
        [
            (
                {
                    "match": {
                        "any": [
                            {"all": [{"field": "data_stream.dataset", "value": "cisco_ios.log"}]},
                            {"all": [{"field": "data_stream.dataset", "value": "cisco_ios.debug"}]},
                        ]
                    }
                },
                "group",
            ),
            (
                {
                    "match": {
                        "any": [
                            {"field": "data_stream.dataset", "value": "cisco_ios.log"},
                            {"all": [{"field": "agent.type", "value": "filebeat"}]},
                        ]
                    }
                },
                "group",
            ),
            (
                {
                    "match": {
                        "any": [
                            {"field": "data_stream.dataset", "value": "cisco_ios.log"},
                            {"field": "data_stream.dataset", "value": "cisco_ios.debug"},
                        ],
                        "negate": True,
                    }
                },
                "negated",
            ),
            (
                {
                    "match": {
                        "any": [
                            {
                                "field": "data_stream.dataset",
                                "value": "cisco_ios.log",
                                "negate": True,
                            },
                            {"field": "data_stream.dataset", "value": "cisco_ios.debug"},
                        ]
                    }
                },
                "negated",
            ),
            (
                {
                    "match": {
                        "field": "data_stream.dataset",
                        "operator": "includes",
                        "value": "cisco",
                        "negate": True,
                    }
                },
                "negated",
            ),
            ({"when": "data_stream.dataset == 'cisco_ios.log'"}, "when"),
        ],
        ids=[
            "nested-groups",
            "mixed-test-and-group",
            "negated-group",
            "negated-branch",
            "negated",
            "when",
        ],
    )
    def test_a_condition_no_table_filter_holds_is_refused_before_any_query(
        self, client: TestClient, admin_headers, origin, expected
    ):
        # The default client fails the test if ClickHouse is queried at all.
        _registries["source"].save_source(Source.model_validate({"source": "cisco-ios", **origin}))

        resp = client.get("/api/v1/schemas/cisco-ios/sample-rows", headers=admin_headers)

        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "match_not_sampleable"
        # The console shows the message as written.
        assert body["detail"] == (
            "Preview is not available for nested or mixed groups, negated matches or CEL "
            "matches until the source is deployed and its own table can be read."
        )
        assert body.items() >= {"source": "cisco-ios", "match": expected}.items()

    @pytest.mark.parametrize(
        ("origin", "label"),
        [
            ({"external": {}}, "acme-logs"),
            (
                {
                    "fetcher": {"source_type": "aws", "topic": "own"},
                    "schema": {"meta_schema": SCHEMA_PATH, "meta_schema_version": "1.0.0"},
                },
                "acme-logs",
            ),
            ({"fetcher": {"source_type": "aws", "topic": "main"}}, "main"),
        ],
        ids=["external", "fetcher-own", "fetcher-main"],
    )
    def test_an_origin_with_no_match_reads_the_landing_table_by_its_label(
        self, app, client, admin_headers, origin, label
    ):
        ch = _SampleClient()
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        _registries["source"].save_source(Source.model_validate({"source": "acme-logs", **origin}))

        resp = client.get("/api/v1/schemas/acme-logs/sample-rows", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        sql, params = ch.calls[0]
        assert "`_source`" in sql.partition("WHERE")[2]
        assert params["match_value"] == label


class TestPromoteField:
    def test_an_external_source_takes_the_promoted_version(self, client: TestClient, admin_headers):
        _registries["source"].save_source(
            Source.model_validate({"source": "acme-logs", "external": {}})
        )

        resp = client.post(
            "/api/v1/schemas/acme-logs/promote-field",
            json={"json_path": "user.email", "data_type": "string", "schema_path": SCHEMA_PATH},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        source = _registries["source"].get_source("acme-logs")
        assert source.external is not None
        assert source.version(source.current).effective_schema().meta_schema_version == "1.1.0"

    def test_a_source_the_registry_refuses_leaves_the_schema_as_it_was(
        self, client: TestClient, admin_headers, monkeypatch
    ):
        def refused(_source) -> None:
            raise SourceValidationError("refused")

        monkeypatch.setattr(_registries["source"], "_validate_save", refused)

        resp = client.post(
            f"/api/v1/schemas/{NOMETA_SOURCE}/promote-field",
            json={"json_path": "user.email", "data_type": "string", "schema_path": SCHEMA_PATH},
            headers=admin_headers,
        )

        assert (resp.status_code, resp.json()["code"]) == (422, "validation_error")
        assert _schema_versions(client, admin_headers, "1.0.0") == ["1.0.0"]

    def test_requires_auth(self, client: TestClient):
        resp = _promote(client, {}, {"json_path": "user.email", "data_type": "string"})
        assert resp.status_code == 401

    def test_viewer_forbidden(self, client: TestClient, viewer_headers):
        resp = _promote(client, viewer_headers, {"json_path": "user.email", "data_type": "string"})
        assert resp.status_code == 403

    def test_unknown_source_404(self, client: TestClient, admin_headers):
        resp = client.post(
            "/api/v1/schemas/ghost/promote-field",
            json={"json_path": "user.email", "data_type": "string"},
            headers=admin_headers,
        )
        assert resp.status_code == 404

    def test_source_without_meta_schema_422(self, client: TestClient, admin_headers):
        resp = client.post(
            f"/api/v1/schemas/{NOMETA_SOURCE}/promote-field",
            json={"json_path": "user.email", "data_type": "string"},
            headers=admin_headers,
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "no_meta_schema"

    def test_promote_with_schema_path_when_source_unassigned(
        self, client: TestClient, admin_headers
    ):
        resp = client.post(
            f"/api/v1/schemas/{NOMETA_SOURCE}/promote-field",
            json={"json_path": "user.email", "data_type": "string", "schema_path": SCHEMA_PATH},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["schema_version"] == "1.1.0"
        src = client.get(f"/api/v1/sources/{NOMETA_SOURCE}", headers=admin_headers)
        assert src.status_code == 200
        cur = src.json()["current"]
        schema = src.json()["versions"][cur]["schema"]
        assert schema["meta_schema"] == SCHEMA_PATH
        assert schema["meta_schema_version"] == "1.1.0"
        assert src.json()["versions"][cur]["header"]["type"] == "common-header/minimal"
        # Derived, not pinned: the auto-assigned header tracks the profile's
        # `current`, so a profile revision must not fail this test.
        from dfe_engine.schema.schema_loader import SchemaLoader, _resolve_profiles_dir

        minimal_current = SchemaLoader.load_version_metadata(
            _resolve_profiles_dir() / "minimal.yaml"
        )["current"]
        assert src.json()["versions"][cur]["header"]["version"] == minimal_current

    def test_schema_path_rejected_when_source_has_meta_schema(
        self, client: TestClient, admin_headers
    ):
        resp = client.post(
            f"/api/v1/schemas/{PROMO_SOURCE}/promote-field",
            json={
                "json_path": "user.email",
                "data_type": "string",
                "schema_path": "meta/other",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "schema_path_conflict"

    def test_single_commit_creates_new_version(self, client: TestClient, admin_headers):
        resp = _promote(client, admin_headers, {"json_path": "user.email", "data_type": "string"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["schema_version"] == "1.1.0"
        assert "diff" not in body
        assert body["results"][0]["status"] == "ok"
        assert body["results"][0]["column_name"] == "user_email"
        assert body["results"][0]["copy_cel"] == "_json.user.email"
        assert "1.1.0" in _schema_versions(client, admin_headers, "1.1.0")
        src = client.get(f"/api/v1/sources/{PROMO_SOURCE}", headers=admin_headers)
        cur = src.json()["current"]
        assert src.json()["versions"][cur]["schema"]["meta_schema_version"] == "1.1.0"
        assert src.json()["versions"][cur]["header"]["type"] == "timeseries"

    def test_committed_column_has_source_directive(self, client: TestClient, admin_headers):
        _promote(client, admin_headers, {"json_path": "user.email", "data_type": "string"})
        resp = client.get(
            f"/api/v1/schemas/definitions/{SCHEMA_PATH}/versions/columns",
            params={"version": "1.1.0", "page_size": 1000},
            headers=admin_headers,
        )
        columns = {c["name"]: c for c in resp.json()["items"]}
        assert columns["user_email"]["expr"] == "@source: user.email"
        assert columns["user_email"]["type"] == "string"
        assert columns["user_email"]["_field_type"] == "promoted"

    def test_preview_and_committed_column_carry_the_same_directive(
        self, client: TestClient, admin_headers
    ):
        preview = _promote(
            client, admin_headers, {"json_path": "user.email", "data_type": "string"}, dry_run=True
        )
        _promote(client, admin_headers, {"json_path": "user.email", "data_type": "string"})
        resp = client.get(
            f"/api/v1/schemas/definitions/{SCHEMA_PATH}/versions/columns",
            params={"version": "1.1.0", "page_size": 1000},
            headers=admin_headers,
        )
        columns = {c["name"]: c for c in resp.json()["items"]}
        assert preview.json()["diff"]["copy_directives"] == [columns["user_email"]["expr"]]

    def test_dry_run_new_columns_match_json_paths_draft(
        self, app, client: TestClient, admin_headers
    ):
        ch = _DiscoveryClient([("user.email", "String")])
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        discovered = client.get(f"/api/v1/schemas/{PROMO_SOURCE}/json-paths", headers=admin_headers)
        assert discovered.status_code == 200
        draft = next(p["column"] for p in discovered.json()["paths"] if p["path"] == "user.email")
        preview = _promote(
            client,
            admin_headers,
            {"json_path": "user.email", "data_type": "string"},
            dry_run=True,
        )
        assert preview.status_code == 200
        assert preview.json()["diff"]["new_columns"] == [draft]

    def test_dry_run_does_not_commit(self, client: TestClient, admin_headers):
        resp = _promote(
            client,
            admin_headers,
            {"json_path": "user.email", "data_type": "string", "use_case": "exact_match"},
            dry_run=True,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["schema_version"] is None
        assert "diff" in body
        assert body["diff"]["copy_directives"] == ["@source: user.email"]
        assert any("ADD COLUMN" in stmt for stmt in body["diff"]["ddl"])
        # No new version was written.
        assert _schema_versions(client, admin_headers, "1.0.0") == ["1.0.0"]

    def test_an_unknown_use_case_is_refused_at_the_boundary(
        self, client: TestClient, admin_headers
    ):
        """One use case covers every path in the request, so it fails the request."""
        resp = _promote(
            client,
            admin_headers,
            {"json_path": "user.email", "data_type": "string", "use_case": "bloom"},
        )
        assert resp.status_code == 422
        assert "unknown use_case" in resp.text

    def test_a_use_case_the_registry_knows_is_accepted(self, client: TestClient, admin_headers):
        """The vocabulary follows the type registry, not a list held in the router."""
        resp = _promote(
            client,
            admin_headers,
            {"json_path": "user.email", "data_type": "string", "use_case": "word_search"},
            dry_run=True,
        )
        assert resp.status_code == 200
        assert any("tokenizer=splitByNonAlpha" in stmt for stmt in resp.json()["diff"]["ddl"])

    def test_atomic_failure_commits_nothing(self, client: TestClient, admin_headers):
        # Promote once so user.email is already promoted.
        _promote(client, admin_headers, {"json_path": "user.email", "data_type": "string"})
        # Batch re-promote: one fresh path + the already-promoted one, atomic.
        resp = _promote(
            client,
            admin_headers,
            {"json_path": ["user.id", "user.email"], "data_type": "string", "atomic": True},
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "promotion_failed"
        statuses = {r["json_path"]: r["status"] for r in body["results"]}
        assert statuses == {"user.id": "ok", "user.email": "error"}
        # Still only the two versions from the first promotion.
        assert _schema_versions(client, admin_headers, "1.1.0") == ["1.0.0", "1.1.0"]

    def test_best_effort_commits_ok_subset(self, client: TestClient, admin_headers):
        _promote(client, admin_headers, {"json_path": "user.email", "data_type": "string"})
        resp = _promote(
            client,
            admin_headers,
            {"json_path": ["user.id", "user.email"], "data_type": "string", "atomic": False},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["schema_version"] == "1.2.0"
        statuses = {r["json_path"]: r["status"] for r in body["results"]}
        assert statuses == {"user.id": "ok", "user.email": "error"}

    def test_batch_rejects_column_name(self, client: TestClient, admin_headers):
        resp = _promote(
            client,
            admin_headers,
            {"json_path": ["a.b"], "column_name": "x", "data_type": "string"},
        )
        assert resp.status_code == 422

    def test_core_meta_schema_forks_before_promote(self, client: TestClient, admin_headers):
        resp = client.post(
            f"/api/v1/schemas/{CORE_SOURCE}/promote-field",
            json={"json_path": "user.email", "data_type": "string"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["schema_version"] == "1.1.0"
        assert _schema_versions(client, admin_headers, "1.0.0", schema=CORE_SCHEMA_PATH) == [
            "1.0.0"
        ]
        assert "1.1.0" in _schema_versions(client, admin_headers, "1.1.0", schema=CORE_FORK_PATH)
        src = client.get(f"/api/v1/sources/{CORE_SOURCE}", headers=admin_headers).json()
        cur = src["current"]
        schema = src["versions"][cur]["schema"]
        assert schema["meta_schema"] == CORE_FORK_PATH
        assert schema["meta_schema_version"] == "1.1.0"

    @pytest.mark.parametrize(
        ("environment", "held"),
        [("production", True), ("dev", False)],
        ids=["production+team", "dev"],
    )
    def test_core_fork_is_one_write_and_goes_to_review_where_main_refuses_it(
        self, client: TestClient, admin_headers, tmp_path: Path, environment: str, held: bool
    ):
        crud = GitCrud(
            GitopsRepo(local_path=str(tmp_path / "deploy"), push=False), default_registry()
        )
        crud.put("sources", "seed", {"source": "seed"}, "seed")
        previous = _registries["meta_schema"]
        posture = WritePosture(environment=environment, mode="team")
        _registries["meta_schema"] = SchemaRegistry(
            previous._directory, refresh_interval=0, crud=crud, posture=posture
        )
        previous.close()
        before = crud.head_revision()

        resp = client.post(
            f"/api/v1/schemas/{CORE_SOURCE}/promote-field",
            json={"json_path": "user.email", "data_type": "string"},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["schema_version"] == "1.1.0"
        assert (resp.headers.get("X-DFE-Review-Required") == "true") is held
        assert (crud.head_revision() == before) is held
        assert (crud.list("meta_schemas") == []) is held
        branches = [
            ref
            for ref in Repo(str(crud.repo_path)).refs.allkeys()
            if ref.startswith(b"refs/heads/dfe/")
        ]
        assert len(branches) == (1 if held else 0)
        if held:
            # The fork and its promoted version are one commit on the branch.
            repo = Repo(str(crud.repo_path))
            tip = repo[repo.refs[branches[0]]]
            assert isinstance(tip, Commit)
            _mode, blob_id = tree_lookup_path(
                repo.__getitem__,
                tip.tree,
                b"config/schemas/definitions/meta/core-source_core_tpl.yaml",
            )
            blob = repo[blob_id]
            assert isinstance(blob, Blob)
            assert list(yaml_load_string(blob.data.decode())["versions"]) == [
                "1.0.0",
                "1.1.0",
            ]

    def test_core_meta_schema_dry_run_does_not_fork(
        self, settings: DFESettings, client: TestClient, admin_headers
    ):
        fork_file = Path(settings.schemas.schemas_dir) / "meta" / "core-source_core_tpl.yaml"
        assert not fork_file.is_file()
        resp = client.post(
            f"/api/v1/schemas/{CORE_SOURCE}/promote-field",
            json={"json_path": "user.email", "data_type": "string"},
            headers=admin_headers,
            params={"dry_run": True},
        )
        assert resp.status_code == 200
        assert not fork_file.is_file()
        assert _schema_versions(client, admin_headers, "1.0.0", schema=CORE_SCHEMA_PATH) == [
            "1.0.0"
        ]

    def test_second_promote_uses_existing_fork(self, client: TestClient, admin_headers):
        client.post(
            f"/api/v1/schemas/{CORE_SOURCE}/promote-field",
            json={"json_path": "user.email", "data_type": "string"},
            headers=admin_headers,
        )
        resp = client.post(
            f"/api/v1/schemas/{CORE_SOURCE}/promote-field",
            json={"json_path": "user.id", "data_type": "integer"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["schema_version"] == "1.2.0"
        versions = _schema_versions(client, admin_headers, "1.2.0", schema=CORE_FORK_PATH)
        assert versions == ["1.0.0", "1.1.0", "1.2.0"]
        assert _schema_versions(client, admin_headers, "1.0.0", schema=CORE_SCHEMA_PATH) == [
            "1.0.0"
        ]

    def test_promote_auto_type_queries_landing_when_table_missing(
        self, app, client: TestClient, admin_headers
    ):
        landing = landing_table_name()
        db = app.state.settings.clickhouse.effective_data_database
        ch = _DiscoveryClient([("user.email", "String")])
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        resp = _promote(client, admin_headers, {"json_path": "user.email"}, dry_run=True)
        assert resp.status_code == 200
        discovery_sql, params = next(
            (sql, p) for sql, p in ch.calls if "JSONDynamicPathsWithTypes" in sql
        )
        assert f"FROM `{db}`.`{landing}`" in discovery_sql
        assert params.get("match_value") == PROMO_SOURCE


class TestAConfigStillNamingAnotherLandingTable:
    """A deployment config carrying the retired ``clickhouse.landing_table`` moves nothing.

    The bootstrap creates the table the manifest names, so a read from the old key
    would query a table that does not exist.
    """

    @pytest.fixture
    def settings(self, tmp_path: Path) -> DFESettings:
        return make_api_settings(tmp_path).model_copy(
            update={"clickhouse": ClickHouseSettings.model_validate({"landing_table": "inbox"})}
        )

    def test_json_paths_query_the_manifest_s_table(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        ch = _DiscoveryClient()
        app.dependency_overrides[get_clickhouse_client] = lambda: ch

        resp = client.get(f"/api/v1/schemas/{NOMETA_SOURCE}/json-paths", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["table"] == f"{db}.main"
        assert f"FROM `{db}`.`main`" in ch.calls[0][0]

    def test_sample_rows_read_the_manifest_s_table(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        ch = _SampleClient()
        app.dependency_overrides[get_clickhouse_client] = lambda: ch

        resp = client.get(f"/api/v1/schemas/{NOMETA_SOURCE}/sample-rows", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert f"FROM `{db}`.`main`" in ch.calls[-1][0]

    def test_a_promotion_discovers_on_the_manifest_s_table(self, app, client, admin_headers):
        db = app.state.settings.clickhouse.effective_data_database
        ch = _DiscoveryClient([("user.email", "String")])
        app.dependency_overrides[get_clickhouse_client] = lambda: ch

        resp = _promote(client, admin_headers, {"json_path": "user.email"}, dry_run=True)

        assert resp.status_code == 200, resp.text
        discovery_sql = next(sql for sql, _ in ch.calls if "JSONDynamicPathsWithTypes" in sql)
        assert f"FROM `{db}`.`main`" in discovery_sql

    def test_the_landing_source_is_the_one_the_manifest_names(self, client, admin_headers):
        assert client.get("/api/v1/sources/main", headers=admin_headers).status_code == 200
        assert client.get("/api/v1/sources/inbox", headers=admin_headers).status_code == 404


class TestPromoteFieldOnLandingSource:
    """The landing source's columns are the fixed common header: nothing promotes into it."""

    def test_promote_is_refused_and_writes_nothing(
        self, settings: DFESettings, client: TestClient, admin_headers
    ):
        landing = landing_table_name()
        resp = client.post(
            f"/api/v1/schemas/{landing}/promote-field",
            json={"json_path": "user.email", "data_type": "string", "schema_path": SCHEMA_PATH},
            headers=admin_headers,
        )

        assert resp.status_code == 409
        body = resp.json()
        assert body["code"] == "conflict"
        assert f"cannot promote a field on source {landing!r}" in body["detail"]
        assert _schema_versions(client, admin_headers, "1.0.0") == ["1.0.0"]
        src = client.get(f"/api/v1/sources/{landing}", headers=admin_headers).json()
        assert src["resource_type"] == "core"
        assert src["versions"][src["current"]]["schema"].get("meta_schema") is None

    def test_a_dry_run_is_refused_too(
        self, settings: DFESettings, client: TestClient, admin_headers
    ):
        resp = client.post(
            f"/api/v1/schemas/{landing_table_name()}/promote-field",
            json={"json_path": "user.email", "data_type": "string", "schema_path": SCHEMA_PATH},
            headers=admin_headers,
            params={"dry_run": True},
        )

        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"

    def test_a_core_meta_schema_is_not_forked_for_it(
        self, settings: DFESettings, client: TestClient, admin_headers
    ):
        """Naming a core meta-schema would otherwise fork it to ``meta/<landing>_core_tpl``."""
        landing = landing_table_name()
        fork_file = Path(settings.schemas.schemas_dir) / "meta" / f"{landing}_core_tpl.yaml"

        resp = client.post(
            f"/api/v1/schemas/{landing}/promote-field",
            json={
                "json_path": "user.email",
                "data_type": "string",
                "schema_path": CORE_SCHEMA_PATH,
            },
            headers=admin_headers,
        )

        assert resp.status_code == 409
        assert not fork_file.exists()
        assert _schema_versions(client, admin_headers, "1.0.0", schema=CORE_SCHEMA_PATH) == [
            "1.0.0"
        ]

    def test_json_path_discovery_stays_open(
        self, app, settings: DFESettings, client: TestClient, admin_headers
    ):
        db = app.state.settings.clickhouse.effective_data_database
        landing = landing_table_name()
        app.dependency_overrides[get_clickhouse_client] = lambda: _DiscoveryClient()

        resp = client.get(f"/api/v1/schemas/{landing}/json-paths", headers=admin_headers)

        assert resp.status_code == 200
        assert resp.json()["table"] == f"{db}.{landing}"
        assert resp.json()["paths"][0]["path"] == "user.id"

    def test_sample_rows_stay_open(
        self, app, settings: DFESettings, client: TestClient, admin_headers
    ):
        app.dependency_overrides[get_clickhouse_client] = lambda: _SampleClient()

        resp = client.get(
            f"/api/v1/schemas/{landing_table_name()}/sample-rows",
            headers=admin_headers,
        )

        assert resp.status_code == 200
        assert resp.json()["rows"] == [{"_json": {"user": {"id": 1}}}]
