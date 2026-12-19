#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_sources_engines.py
#  Purpose:      The source reference reads: the table engines a source may select and the names it may not take
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import pytest
from fastapi.testclient import TestClient

from dfe_engine.schema.plan import data_table_names
from tests.support.accounts import session_token

ENGINES = "/api/v1/sources/engines"
RESERVED_NAMES = "/api/v1/sources/reserved-names"


class TestListTableEngines:
    def test_lists_every_registry_engine_with_its_argument_rule(
        self, admin_headers: dict, client: TestClient
    ):
        resp = client.get(ENGINES, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        body = resp.json()
        engines = {item["name"]: item for item in body["items"]}
        assert body["total_size"] == len(engines)
        assert engines["MergeTree"]["arguments"] == "none"
        assert engines["MergeTree"]["argument_hint"] == ""
        assert engines["CollapsingMergeTree"]["arguments"] == "required"
        assert engines["ReplacingMergeTree"]["description"]


class TestListReservedNames:
    def test_lists_the_core_tables_of_the_data_database_in_name_order(
        self, admin_headers: dict, api_settings, client: TestClient
    ):
        resp = client.get(RESERVED_NAMES, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        body = resp.json()
        names = body["items"]
        database = api_settings.clickhouse.effective_data_database
        assert names == sorted(data_table_names(data_database=database))
        assert body["total_size"] == len(names)
        assert body["next_page_token"] is None
        assert {"main", "dlq", "detection", "repository"} <= set(names)

    def test_pages_like_every_other_list(self, admin_headers: dict, client: TestClient):
        everything = client.get(RESERVED_NAMES, headers=admin_headers).json()["items"]

        first = client.get(RESERVED_NAMES, headers=admin_headers, params={"page_size": 2}).json()
        second = client.get(
            RESERVED_NAMES,
            headers=admin_headers,
            params={"page_size": 2, "page_token": first["next_page_token"]},
        ).json()

        assert first["items"] == everything[:2]
        assert second["items"] == everything[2:4]
        assert first["total_size"] == len(everything)

    @pytest.mark.parametrize("name", ["dlq", "detection", "repository"])
    def test_a_name_it_lists_is_refused_when_a_source_is_saved(
        self, admin_headers: dict, client: TestClient, sample_source: dict, name: str
    ):
        """The listing and the save gate read one set, so a console can refuse the name first."""
        assert name in client.get(RESERVED_NAMES, headers=admin_headers).json()["items"]

        saved = client.post(
            "/api/v1/sources", json={**sample_source, "source": name}, headers=admin_headers
        )

        assert saved.status_code == 409, saved.text
        assert saved.json()["code"] == "conflict"
        assert "which the core schema owns" in saved.json()["detail"]


@pytest.mark.parametrize("route", [ENGINES, RESERVED_NAMES])
class TestSourceReferenceReadAccess:
    def test_requires_authentication(self, client: TestClient, route: str):
        assert client.get(route).status_code == 401

    def test_requires_source_read(self, api_settings, app, client: TestClient, route: str):
        app.state.role_store.create(
            "no-sources", description="test", permissions=["lifecycle:read"]
        )
        app.state.role_config = app.state.role_store.load_config()
        app.state.group_store.create("grp-no-sources", roles=["no-sources"])
        app.state.account_store.create("nosrc", "pw-12345", groups=["grp-no-sources"])
        app.state.group_store.add_member("grp-no-sources", "nosrc")
        token = session_token(
            app,
            api_settings,
            {
                "groups": ["grp-no-sources"],
                "org_id": "test-org",
                "roles": ["no-sources"],
                "sub": "nosrc",
            },
        )

        resp = client.get(route, headers={"Authorization": f"Bearer {token}"})

        assert resp.status_code == 403
