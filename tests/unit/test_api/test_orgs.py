#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_orgs.py
#  Purpose:      Tests for org CRUD REST endpoints
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for /api/v1/orgs endpoints.

Uses the shared conftest fixtures (client, admin_headers, viewer_headers).
"""

import errno
import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dfe_engine.api.deps import _registries
from dfe_engine.auth.groups import GroupStore
from dfe_engine.auth.membership import sync_account_groups_for_membership_change
from dfe_engine.settings import SeedOrg
from tests.support.accounts import session_token
from tests.support.present import present
from tests.support.reauth import create_app_without_reauth

# ---------------------------------------------------------------------------
# POST /api/v1/orgs
# ---------------------------------------------------------------------------


class TestCreateOrg:
    def test_create_org_returns_201(self, client, admin_headers):
        resp = client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["acme", "acme-sub"]},
            headers=admin_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "acme"
        assert data["org_ids"] == ["acme", "acme-sub"]
        assert data["enabled"] is True

    @pytest.mark.parametrize(
        ("display_name", "status"),
        [("Acme Corp", 201), ("a" * 256, 201), ("a" * 257, 422)],
        ids=["plain", "at-cap", "over-cap"],
    )
    def test_create_org_with_display_name(self, client, admin_headers, display_name, status):
        resp = client.post(
            "/api/v1/orgs",
            json={"name": "acme", "display_name": display_name},
            headers=admin_headers,
        )
        assert resp.status_code == status, resp.text
        if status == 201:
            assert resp.json()["display_name"] == display_name

    def test_create_org_duplicate_returns_409(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        resp = client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"

    def test_create_org_tenant_id_already_declared_returns_409(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["t-acme-1"]},
            headers=admin_headers,
        )
        resp = client.post(
            "/api/v1/orgs",
            json={"name": "beta", "org_ids": ["t-acme-1"]},
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"
        assert [(e["field"], e["code"]) for e in resp.json()["errors"]] == [
            ("org_ids", "org_id_taken")
        ]
        assert resp.json()["detail"].startswith("Organisation ID 't-acme-1' already belongs to")

    def test_create_org_tenant_id_equal_to_another_orgs_name_returns_409(
        self, client, admin_headers
    ):
        client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)
        resp = client.post(
            "/api/v1/orgs",
            json={"name": "beta", "org_ids": ["acme"]},
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"

    def test_create_org_name_equal_to_another_orgs_tenant_id_returns_409(
        self, client, admin_headers
    ):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["t-acme-1"]},
            headers=admin_headers,
        )
        resp = client.post(
            "/api/v1/orgs",
            json={"name": "t-acme-1"},
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"
        assert [e["field"] for e in resp.json()["errors"]] == ["name"]

    def test_create_org_may_keep_its_own_name_among_its_tenant_ids(self, client, admin_headers):
        resp = client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["acme", "acme-sub"]},
            headers=admin_headers,
        )
        assert resp.status_code == 201
        assert resp.json()["org_ids"] == ["acme", "acme-sub"]

    @pytest.mark.parametrize(
        "name",
        ["../../escape", "a" * 65],
        ids=["path-traversal", "longer-than-64"],
    )
    def test_create_org_refuses_a_name_before_saving_it(self, client, admin_headers, name):
        resp = client.post(
            "/api/v1/orgs",
            headers=admin_headers,
            json={"name": name},
        )
        assert resp.status_code == 422
        assert [e["field"] for e in resp.json()["errors"]] == ["name"]
        listed = client.get("/api/v1/orgs", headers=admin_headers).json()
        assert listed["items"] == []

    def test_create_org_with_the_longest_name_gets_its_role_groups(self, client, admin_headers):
        name = "a" * 64
        resp = client.post("/api/v1/orgs", headers=admin_headers, json={"name": name})
        assert resp.status_code == 201
        groups = client.get("/api/v1/auth/groups", headers=admin_headers).json()["items"]
        assert {f"{name}-admins", f"{name}-viewers"} <= {g["name"] for g in groups}

    def test_create_org_sets_timestamps(self, client, admin_headers):
        resp = client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        data = resp.json()
        assert data["created_at"] != ""
        assert data["updated_at"] != ""


# ---------------------------------------------------------------------------
# GET /api/v1/orgs
# ---------------------------------------------------------------------------


class TestListOrgs:
    def test_a_fresh_deployment_lists_no_org(self, client, admin_headers):
        resp = client.get("/api/v1/orgs", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["items"] == []
        assert body["total_size"] == 0

    def test_list_returns_created_orgs(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        client.post(
            "/api/v1/orgs",
            json={"name": "beta"},
            headers=admin_headers,
        )
        resp = client.get("/api/v1/orgs", headers=admin_headers)
        assert resp.status_code == 200
        names = {o["name"] for o in resp.json()["items"]}
        assert names == {"acme", "beta"}

    def test_list_viewer_can_read(self, client, admin_headers, viewer_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        resp = client.get("/api/v1/orgs", headers=viewer_headers)
        assert resp.status_code == 200
        assert [o["name"] for o in resp.json()["items"]] == ["acme"]


# ---------------------------------------------------------------------------
# GET /api/v1/orgs/{name}
# ---------------------------------------------------------------------------


class TestGetOrg:
    def test_get_existing_org(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme", "display_name": "Acme Corp"},
            headers=admin_headers,
        )
        resp = client.get("/api/v1/orgs/acme", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json()["name"] == "acme"
        assert resp.json()["display_name"] == "Acme Corp"

    def test_get_nonexistent_returns_404(self, client, admin_headers):
        resp = client.get("/api/v1/orgs/nobody", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_get_viewer_can_read(self, client, admin_headers, viewer_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        resp = client.get("/api/v1/orgs/acme", headers=viewer_headers)
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# PUT /api/v1/orgs/{name}
# ---------------------------------------------------------------------------


class TestUpdateOrg:
    @pytest.mark.parametrize(
        ("display_name", "status"),
        [("Acme Updated", 200), ("a" * 257, 422)],
        ids=["plain", "over-cap"],
    )
    def test_update_display_name(self, client, admin_headers, display_name, status):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/orgs/acme",
            json={"display_name": display_name},
            headers=admin_headers,
        )
        assert resp.status_code == status, resp.text
        if status == 200:
            assert resp.json()["display_name"] == display_name

    def test_update_org_ids(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["acme"]},
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/orgs/acme",
            json={"org_ids": ["acme", "acme-new"]},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["org_ids"] == ["acme", "acme-new"]

    def test_update_with_no_org_ids_keeps_the_name_as_its_id(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["t-acme-1"]},
            headers=admin_headers,
        )
        resp = client.put("/api/v1/orgs/acme", json={"org_ids": []}, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["org_ids"] == ["acme"]

    def test_update_disable_org(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/orgs/acme",
            json={"enabled": False},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["enabled"] is False

    @pytest.mark.parametrize(
        ("body", "expected_details"),
        [
            (
                {"org_ids": ["acme", "acme-new"]},
                {"org_ids": {"after": ["acme", "acme-new"], "before": ["acme"]}},
            ),
            ({"enabled": False}, {"enabled": {"after": False, "before": True}}),
            ({"org_ids": ["acme"]}, None),
        ],
        ids=["org_ids", "disabled", "unchanged"],
    )
    def test_update_is_audited_with_what_changed(
        self, admin_headers, audit_events, client, body, expected_details
    ):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["acme"]},
            headers=admin_headers,
        )
        resp = client.put("/api/v1/orgs/acme", json=body, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        updates = [e["details"] for e in audit_events if e["event"] == "org.updated"]
        assert updates == ([] if expected_details is None else [expected_details])

    def test_update_tenant_id_already_declared_returns_409(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["t-acme-1"]},
            headers=admin_headers,
        )
        client.post(
            "/api/v1/orgs",
            json={"name": "beta", "org_ids": ["t-beta-1"]},
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/orgs/beta",
            json={"org_ids": ["t-acme-1"]},
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"
        assert [e["field"] for e in resp.json()["errors"]] == ["org_ids"]
        assert "'t-acme-1' already belongs to" in resp.json()["detail"]
        assert client.get("/api/v1/orgs/beta", headers=admin_headers).json()["org_ids"] == [
            "t-beta-1"
        ]

    def test_update_may_keep_its_own_name_among_its_tenant_ids(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme", "org_ids": ["acme"]},
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/orgs/acme",
            json={"org_ids": ["acme", "acme-new"]},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["org_ids"] == ["acme", "acme-new"]

    def test_update_viewer_forbidden(self, client, admin_headers, viewer_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/orgs/acme",
            json={"display_name": "Hacked"},
            headers=viewer_headers,
        )
        assert resp.status_code == 403


# An empty id matches every untenanted row and a comma splits the ClickHouse pin. The last is past the 128-character cap.
_REFUSED_IDS = ["", " acme", "a,b", "acme\n", "a" * 129]


class TestTenantIdShape:
    @pytest.mark.parametrize("tenant", _REFUSED_IDS)
    def test_create_refuses_a_tenant_id_it_cannot_keep(self, client, admin_headers, tenant):
        resp = client.post(
            "/api/v1/orgs", json={"name": "acme", "org_ids": [tenant]}, headers=admin_headers
        )

        assert resp.status_code == 422
        assert client.get("/api/v1/orgs/acme", headers=admin_headers).status_code == 404

    @pytest.mark.parametrize("tenant", _REFUSED_IDS)
    def test_update_refuses_a_tenant_id_it_cannot_keep(self, client, admin_headers, tenant):
        client.post(
            "/api/v1/orgs", json={"name": "acme", "org_ids": ["t-acme-1"]}, headers=admin_headers
        )

        resp = client.put(
            "/api/v1/orgs/acme", json={"org_ids": ["t-acme-1", tenant]}, headers=admin_headers
        )

        assert resp.status_code == 422
        stored = client.get("/api/v1/orgs/acme", headers=admin_headers).json()
        assert stored["org_ids"] == ["t-acme-1"]

    def test_a_tenant_id_a_source_sends_verbatim_is_accepted(self, client, admin_headers):
        tenants = ["Acme Corp", "aws:123456789012", "3f2a9c1e-7b4d-4e8a-9f0e-2c6d1b8a5e3f"]

        resp = client.post(
            "/api/v1/orgs", json={"name": "acme", "org_ids": tenants}, headers=admin_headers
        )

        assert resp.status_code == 201
        assert resp.json()["org_ids"] == tenants


# ---------------------------------------------------------------------------
# DELETE /api/v1/orgs/{name}
# ---------------------------------------------------------------------------


class TestDeleteOrg:
    def test_delete_returns_204(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        resp = client.delete("/api/v1/orgs/acme", headers=admin_headers)
        assert resp.status_code == 204

    def test_delete_removes_org(self, client, admin_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        client.delete("/api/v1/orgs/acme", headers=admin_headers)
        resp = client.get("/api/v1/orgs/acme", headers=admin_headers)
        assert resp.status_code == 404

    def test_delete_viewer_forbidden(self, client, admin_headers, viewer_headers):
        client.post(
            "/api/v1/orgs",
            json={"name": "acme"},
            headers=admin_headers,
        )
        resp = client.delete("/api/v1/orgs/acme", headers=viewer_headers)
        assert resp.status_code == 403

    def test_a_recreated_org_takes_no_admin_its_delete_could_not_remove(
        self, client, app, admin_headers, api_settings, monkeypatch
    ):
        client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)
        app.state.account_store.create("kim", "pw-kim-2026-long")
        app.state.group_store.add_member("acme-admins", "kim")
        sync_account_groups_for_membership_change(
            app.state.account_store, "acme-admins", added=["kim"]
        )
        token = session_token(app, api_settings, {"sub": "kim"})
        kim = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/v1/auth/accounts", headers=kim).status_code == 200

        with monkeypatch.context() as patched:
            _group_writes_fail(patched, "acme-admins")
            gone = client.delete("/api/v1/orgs/acme", headers=admin_headers)
            stuck = client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)
            absent = client.get("/api/v1/orgs/acme", headers=admin_headers)
        made = client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)

        assert client.get("/api/v1/auth/accounts", headers=kim).status_code == 403
        assert present(app.state.group_store.get("acme-admins")).members == []
        assert made.status_code == 201, made.text
        assert gone.status_code == 500, gone.text
        assert "The org is deleted" in gone.json()["detail"]
        assert "acme-admins" in gone.json()["detail"]
        assert stuck.status_code == 503, stuck.text
        assert "not created" in stuck.json()["detail"]
        assert absent.status_code == 404


def test_a_seeded_org_takes_no_admin_left_from_before(api_settings):
    api_settings.orgs.seed_orgs = [SeedOrg(name="acme")]
    app = create_app_without_reauth(settings=api_settings)
    with TestClient(app):
        app.state.account_store.create("kim", "pw-kim-2026-long")
        app.state.group_store.add_member("acme-admins", "kim")
        app.state.api_key_store.create("left", groups=["acme-admins"])
        # A delete that stopped after the record went.
        app.state.org_registry.delete("acme")
    _registries.clear()

    app = create_app_without_reauth(settings=api_settings)
    with TestClient(app):
        seeded = app.state.org_registry.get("acme")
        members = present(app.state.group_store.get("acme-admins")).members
        key = app.state.api_key_store.get("left")
    _registries.clear()

    assert (seeded is not None, members, key) == (True, [], None)


@pytest.mark.parametrize("how", ["removed", "emptied"])
def test_a_lost_organisations_folder_keeps_a_seeded_orgs_people(api_settings, how):
    api_settings.orgs.seed_orgs = [SeedOrg(name="acme")]
    orgs_dir = Path(api_settings.config_dir) / "orgs"
    app = create_app_without_reauth(settings=api_settings)
    with TestClient(app):
        app.state.account_store.create("kim", "pw-kim-2026-long")
        app.state.account_store.create("local", "pw-local-2026-long", org="acme")
        app.state.group_store.add_member("acme-admins", "kim")
        app.state.api_key_store.create("live", groups=["acme-admins"])
    _registries.clear()
    shutil.rmtree(orgs_dir)
    if how == "emptied":
        orgs_dir.mkdir()

    app = create_app_without_reauth(settings=api_settings)
    with TestClient(app):
        seeded = app.state.org_registry.get("acme")
        members = present(app.state.group_store.get("acme-admins")).members
        key = app.state.api_key_store.get("live")
        account = app.state.account_store.get("local")
    _registries.clear()

    assert (seeded is not None, members) == (True, ["kim"])
    assert (key is not None, account is not None) == (True, True)


@contextmanager
def _group_unloadable(app, name: str):
    """Damage group *name*'s file, and put it back after."""
    path = app.state.group_store._path(name)
    kept = path.read_text(encoding="utf-8")
    path.write_text("members: [", encoding="utf-8")
    yield
    path.write_text(kept, encoding="utf-8", newline="\n")


def test_a_delete_over_a_group_file_that_does_not_load_changes_nothing(client, app, admin_headers):
    client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)
    client.put(
        "/api/v1/orgs/acme/ingest-credentials/agents",
        json={"listeners": ["http"]},
        headers={**admin_headers, "If-None-Match": "*"},
    )
    app.state.api_key_store.create("bound", groups=["acme-viewers"], org="acme")

    with _group_unloadable(app, "acme-admins"):
        refused = client.delete("/api/v1/orgs/acme", headers=admin_headers)
        kept = (
            client.get("/api/v1/orgs/acme", headers=admin_headers).status_code,
            app.state.org_registry.ingest_credentials.get("agents") is not None,
            app.state.api_key_store.get("bound") is not None,
        )
    gone = client.delete("/api/v1/orgs/acme", headers=admin_headers)

    assert (refused.status_code, kept) == (503, (200, True, True))
    assert "nothing changed" in refused.json()["detail"]
    assert gone.status_code == 204, gone.text


def test_a_create_over_a_group_file_that_does_not_load_makes_nothing(client, app, admin_headers):
    client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)
    # A delete that stopped after the record went.
    app.state.org_registry.delete("acme")

    with _group_unloadable(app, "acme-admins"):
        refused = client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)
        absent = client.get("/api/v1/orgs/acme", headers=admin_headers)
    made = client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)

    assert (refused.status_code, absent.status_code, made.status_code) == (503, 404, 201)


def test_an_org_name_differing_only_in_case_from_a_stored_group_is_a_conflict(
    client, app, admin_headers
):
    client.post("/api/v1/orgs", json={"name": "Acme"}, headers=admin_headers)

    resp = client.post("/api/v1/orgs", json={"name": "acme"}, headers=admin_headers)

    assert (resp.status_code, resp.json()["code"]) == (409, "conflict")
    assert "'Acme-admins'" in resp.json()["detail"]
    assert app.state.org_registry.get("acme") is None


def _group_writes_fail(monkeypatch, name: str) -> None:
    """Fail every update of group *name*, as a full disk would."""
    real = GroupStore.update

    def update(self, group, **fields):
        if group == name:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, group, **fields)

    monkeypatch.setattr(GroupStore, "update", update)


# ---------------------------------------------------------------------------
# GET /api/v1/orgs/available-ids
# ---------------------------------------------------------------------------


class _FakeClickHouse:
    def __init__(self, tables: list[str], ids: list[str]) -> None:
        self.tables = tables
        self.ids = ids
        self.id_reads: list[tuple[str, dict | None]] = []

    def execute(self, sql: str, parameters=None, settings=None):
        if "system.columns" in sql:
            return [(t,) for t in self.tables]
        self.id_reads.append((sql, settings))
        return [(i,) for i in self.ids]


def _use(app, ch) -> None:
    from dfe_engine.api.deps import get_clickhouse_client

    app.dependency_overrides[get_clickhouse_client] = lambda: ch


class TestAvailableOrgIds:
    def test_the_ids_the_data_carries_are_offered(self, client, app, admin_headers):
        _use(app, _FakeClickHouse(["filebeat"], ["acme", "globex"]))

        resp = client.get("/api/v1/orgs/available-ids", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["org_ids"] == ["acme", "globex"]

    @pytest.mark.parametrize(
        ("configured", "asked", "limit"),
        [
            pytest.param({}, "", 200, id="default"),
            pytest.param({"available_ids_limit": 5}, "", 5, id="configured"),
            pytest.param({"available_ids_limit": 5}, "?limit=9", 9, id="caller-wins"),
        ],
    )
    def test_the_limit_and_timeout_come_from_settings(
        self, client, app, admin_headers, configured, asked, limit
    ):
        ch = _FakeClickHouse(["filebeat"], ["acme"])
        _use(app, ch)
        app.state.settings.orgs.available_ids_timeout_seconds = 3
        for key, value in configured.items():
            setattr(app.state.settings.orgs, key, value)

        resp = client.get(f"/api/v1/orgs/available-ids{asked}", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        sql, settings = ch.id_reads[0]
        assert sql.endswith(f"LIMIT {limit}")
        assert settings == {"max_execution_time": 3}

    def test_a_deployment_with_no_ingested_data_offers_nothing(self, client, app, admin_headers):
        _use(app, _FakeClickHouse([], []))

        resp = client.get("/api/v1/orgs/available-ids", headers=admin_headers)

        assert resp.status_code == 200
        assert resp.json()["org_ids"] == []

    def test_the_literal_path_wins_over_the_org_name_route(self, client, app, admin_headers):
        # Declared above /{name}, so this is not read as an org called available-ids.
        _use(app, _FakeClickHouse(["filebeat"], ["acme"]))

        resp = client.get("/api/v1/orgs/available-ids", headers=admin_headers)

        assert resp.status_code == 200
        assert "org_ids" in resp.json()
        assert "display_name" not in resp.json()

    def test_a_viewer_is_refused(self, client, app, viewer_headers):
        _use(app, _FakeClickHouse(["filebeat"], ["acme"]))

        resp = client.get("/api/v1/orgs/available-ids", headers=viewer_headers)

        assert resp.status_code == 403

    def test_a_clickhouse_failure_is_reported_rather_than_read_as_no_ids(
        self, client, app, admin_headers
    ):
        class Broken:
            def execute(self, sql, parameters=None, settings=None):
                raise RuntimeError("clickhouse is down")

        _use(app, Broken())

        resp = client.get("/api/v1/orgs/available-ids", headers=admin_headers)

        assert resp.status_code == 503
        assert resp.json()["code"] == "discovery_failed"
