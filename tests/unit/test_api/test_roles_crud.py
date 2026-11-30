"""Tests for /api/v1/auth/roles endpoints."""

import pytest

from dfe_engine.api.v1.roles import CreateRoleRequest
from dfe_engine.auth.roles import builtin_core_role_names


class TestRolesScopes:
    def test_list_scopes(self, client, admin_headers):
        resp = client.get("/api/v1/auth/roles/scopes", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert "total_size" in body
        assert "config:read" in body["items"]
        assert body["wildcard"] is True
        assert body["argo_namespace_prefix"] == "argo:"

    def test_list_scopes_search_and_prefix(self, client, admin_headers):
        resp = client.get(
            "/api/v1/auth/roles/scopes",
            params={"search": "config", "prefix": "config:", "page_size": 5},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) <= 5
        assert all(s.startswith("config:") for s in body["items"])
        assert all("config" in s.lower() for s in body["items"])


class TestRolesCrud:
    def test_list_roles_includes_builtin(self, client, admin_headers):
        resp = client.get("/api/v1/auth/roles", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert "items" in body
        assert body["total_size"] >= 1
        by_name = {r["name"]: r for r in body["items"]}
        assert "admin" in by_name
        assert by_name["admin"]["resource_type"] == "core"

    def test_list_roles_filter_resource_type_core(self, client, admin_headers):
        resp = client.get(
            "/api/v1/auth/roles",
            params={"resource_type": "core"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        roles = resp.json()["items"]
        assert roles
        assert all(r["resource_type"] == "core" for r in roles)
        assert any(r["name"] == "admin" for r in roles)

    def test_list_roles_search_and_pagination(self, client, admin_headers):
        resp = client.get(
            "/api/v1/auth/roles",
            params={"search": "infra", "page_size": 2},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) <= 2
        assert all(
            "infra" in r["name"].lower() or "infra" in r["description"].lower()
            for r in body["items"]
        )
        assert body["total_size"] >= len(body["items"])

    def test_list_roles_filter_resource_type_custom(self, client, admin_headers):
        client.post(
            "/api/v1/auth/roles",
            json={
                "name": "filter_custom_role",
                "description": "",
                "permissions": ["query:execute"],
            },
            headers=admin_headers,
        )
        resp = client.get(
            "/api/v1/auth/roles",
            params={"resource_type": "custom"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        roles = resp.json()["items"]
        assert all(r["resource_type"] == "custom" for r in roles)
        assert "admin" not in {r["name"] for r in roles}
        client.delete("/api/v1/auth/roles/filter_custom_role", headers=admin_headers)

    def test_create_rejects_resource_type_in_body(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/roles",
            json={
                "name": "bad_meta",
                "description": "",
                "permissions": ["query:execute"],
                "resource_type": "core",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            (
                "post",
                "/api/v1/auth/roles",
                {"name": "long_desc_2", "description": "a" * 513, "permissions": ["query:execute"]},
            ),
            ("put", "/api/v1/auth/roles/long_desc", {"description": "a" * 513}),
        ],
        ids=["create", "update"],
    )
    def test_a_description_over_512_characters_is_refused(
        self, client, admin_headers, method, path, body
    ):
        client.post(
            "/api/v1/auth/roles",
            json={"name": "long_desc", "description": "", "permissions": ["query:execute"]},
            headers=admin_headers,
        )
        resp = getattr(client, method)(path, json=body, headers=admin_headers)
        assert resp.status_code == 422
        assert [e["field"] for e in resp.json()["errors"]] == ["description"]

    def test_create_get_update_delete(self, client, admin_headers):
        create = client.post(
            "/api/v1/auth/roles",
            json={
                "name": "api_test_role",
                "description": "Temporary",
                "permissions": ["query:execute"],
                "scoped": False,
            },
            headers=admin_headers,
        )
        assert create.status_code == 201
        body = create.json()
        assert body["name"] == "api_test_role"
        assert body["resource_type"] == "custom"

        get_one = client.get("/api/v1/auth/roles/api_test_role", headers=admin_headers)
        assert get_one.status_code == 200

        update = client.put(
            "/api/v1/auth/roles/api_test_role",
            json={"description": "Updated"},
            headers=admin_headers,
        )
        assert update.status_code == 200
        assert update.json()["description"] == "Updated"

        delete = client.delete("/api/v1/auth/roles/api_test_role", headers=admin_headers)
        assert delete.status_code == 204

        missing = client.get("/api/v1/auth/roles/api_test_role", headers=admin_headers)
        assert missing.status_code == 404

    @pytest.mark.parametrize("name", ["", "a/b", "-x", "valid\n", "a" * 129])
    def test_create_refuses_a_name_the_role_routes_cannot_address(
        self, app, client, admin_headers, name
    ):
        resp = client.post(
            "/api/v1/auth/roles",
            json={"name": name, "description": "", "permissions": ["query:execute"]},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "validation_error"
        assert app.state.role_store.get(name) is None

    def test_create_accepts_a_dotted_hyphenated_name_and_its_routes_address_it(
        self, client, admin_headers
    ):
        create = client.post(
            "/api/v1/auth/roles",
            json={"name": "role-1.x", "description": "", "permissions": ["query:execute"]},
            headers=admin_headers,
        )
        assert create.status_code == 201, create.text

        assert client.get("/api/v1/auth/roles/role-1.x", headers=admin_headers).status_code == 200
        delete = client.delete("/api/v1/auth/roles/role-1.x", headers=admin_headers)
        assert delete.status_code == 204

    @pytest.mark.parametrize("name", sorted(builtin_core_role_names()))
    def test_every_shipped_role_name_is_a_name_create_accepts(self, name):
        CreateRoleRequest(name=name, permissions=[])

    def test_a_role_stored_under_a_name_create_now_refuses_stays_editable(
        self, app, client, admin_headers
    ):
        """Guard: the name rule binds create alone, so a role an older engine stored keeps working.

        Role update has no name field, so this passes. It fails if the rule is
        ever applied to the path name of a read or an update.
        """
        app.state.role_store.create("_legacy-ops", description="Old", permissions=["query:execute"])

        update = client.put(
            "/api/v1/auth/roles/_legacy-ops", json={"description": "New"}, headers=admin_headers
        )

        assert update.status_code == 200, update.text
        assert app.state.role_store.get("_legacy-ops").description == "New"
        shown = client.get("/api/v1/auth/roles/_legacy-ops", headers=admin_headers)
        assert shown.json()["description"] == "New"

    def test_delete_role_in_use_returns_409(self, client, admin_headers):
        resp = client.delete("/api/v1/auth/roles/admin", headers=admin_headers)
        assert resp.status_code == 409

    def test_delete_core_role_returns_409(self, client, admin_headers):
        resp = client.delete("/api/v1/auth/roles/infra_viewer", headers=admin_headers)
        assert resp.status_code == 409
        data = resp.json()
        assert data["code"] == "conflict"
        assert data["detail"] == "Core resources can't be mutated"
        assert len(resp.content) > 0

    def test_update_core_role_returns_409(self, client, admin_headers):
        resp = client.put(
            "/api/v1/auth/roles/admin",
            json={
                "description": "Full access to all resources and all orgs",
                "permissions": ["*"],
                "scoped": False,
            },
            headers=admin_headers,
        )
        assert resp.status_code == 409
        data = resp.json()
        assert data["code"] == "conflict"
        assert data["detail"] == "Core resources can't be mutated"
        assert len(resp.content) > 0
