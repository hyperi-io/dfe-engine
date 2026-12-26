#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_saved_objects_after_delete.py
#  Purpose:      Deleting an org or group takes its saved objects, at once or once ClickHouse answers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

from collections.abc import Iterator
from typing import Any

import pytest
from common.fake_repository_ch import FakeRepositoryCH
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.api.deps import _registries
from dfe_engine.repository.clearer import SavedObjects
from dfe_engine.repository.store import RepositoryStore
from dfe_engine.settings import DFESettings, SeedOrg
from tests.support.reauth import create_app_without_reauth

ORGS = "/api/v1/orgs"
GROUPS = "/api/v1/auth/groups"
# The deleted org's own scopes, by name, tenant id and its two groups.
ACME = [
    ("org", "acme"),
    ("org", "t-acme"),
    ("group", "acme-admins"),
    ("group", "acme-viewers"),
]
KEPT = [("org", "beta"), ("group", "beta-admins")]


class _Server(FakeRepositoryCH):
    """The repository table of a ClickHouse that can go down."""

    down = False

    def execute(self, query: str, *args: Any, **kwargs: Any):
        if self.down:
            raise ConnectionError("ClickHouse is down")
        return super().execute(query, *args, **kwargs)

    def query(self, sql: str, *args: Any, **kwargs: Any):
        if self.down:
            raise ConnectionError("ClickHouse is down")
        return super().query(sql, *args, **kwargs)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    RepositoryStore._ensured_databases.clear()
    server = _Server(applied={("dfe", "repository")})
    monkeypatch.setattr(SavedObjects, "client", lambda _self: server)
    yield server
    RepositoryStore._ensured_databases.clear()


def _save(server: _Server, scopes: list[tuple[str, str]]) -> None:
    for scope, scope_id in scopes:
        RepositoryStore(server).put(
            scope, scope_id, "preferences", "default", b"{}", "application/json", "someone"
        )


def _saved(server: _Server) -> set[tuple[str, str]]:
    """The scopes still holding a live object."""
    store = RepositoryStore(server)
    return {
        (scope, scope_id)
        for scope, scope_id in [*ACME, *KEPT, ("group", "ops")]
        if store.list(scope, scope_id, "preferences")
    }


def _marked(app: FastAPI, name: str = "acme") -> bool:
    return (app.state.org_registry._dir / ".deleting" / name).exists()


def _create(client: TestClient, headers: dict[str, str], name: str, *ids: str):
    body = {"name": name, "org_ids": list(ids)} if ids else {"name": name}
    return client.post(ORGS, json=body, headers=headers)


def _reconcile(app: FastAPI) -> None:
    trigger = app.state.saved_objects_reconcile
    trigger.request()
    assert trigger.wait_idle(20)


@pytest.fixture
def orgs(client: TestClient, admin_headers: dict[str, str], server: _Server) -> None:
    for name, tenant in (("acme", "t-acme"), ("beta", "beta")):
        resp = _create(client, admin_headers, name, tenant)
        assert resp.status_code == 201, resp.text
    _save(server, [*ACME, *KEPT])


@pytest.mark.usefixtures("orgs")
class TestOrgDelete:
    def test_takes_its_saved_objects(self, app, client, admin_headers, server):
        assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204

        assert _saved(server) == set(KEPT)
        assert not _marked(app)

    def test_leaves_them_to_the_reconcile_while_clickhouse_is_down(
        self, app, client, admin_headers, server
    ):
        server.down = True
        assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204
        assert _marked(app)

        server.down = False
        _reconcile(app)

        assert _saved(server) == set(KEPT)
        assert not _marked(app)

    @pytest.mark.parametrize(
        ("name", "ids"),
        [("acme", []), ("gamma", ["t-acme"])],
        ids=["the same name", "its tenant id"],
    )
    def test_nothing_takes_what_it_held_until_they_are_gone(
        self, name, ids, app, client, admin_headers, server
    ):
        server.down = True
        assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204

        refused = _create(client, admin_headers, name, *ids)

        assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")
        assert app.state.org_registry.get(name) is None
        assert app.state.group_store.get(f"{name}-admins") is None

        server.down = False
        created = _create(client, admin_headers, name, *ids)

        assert created.status_code == 201, created.text
        assert _saved(server) == set(KEPT)
        assert not _marked(app)

    def test_another_org_cannot_take_its_tenant_id_by_an_update(
        self, app, client, admin_headers, server
    ):
        server.down = True
        assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204

        refused = client.put(
            f"{ORGS}/beta", json={"org_ids": ["beta", "t-acme"]}, headers=admin_headers
        )

        assert refused.status_code == 503, refused.text
        assert app.state.org_registry.get("beta").org_ids == ["beta"]

    def test_the_seed_waits_for_them(
        self, client, admin_headers, api_settings: DFESettings, server
    ):
        server.down = True
        assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204
        api_settings.orgs.seed_orgs = [SeedOrg(name="acme")]

        seeded = []
        for down in (True, False):
            server.down = down
            _registries.clear()
            again = create_app_without_reauth(settings=api_settings)
            with TestClient(again):
                seeded.append(again.state.org_registry.get("acme") is not None)
        _registries.clear()

        assert seeded == [False, True]
        assert _saved(server) == set(KEPT)


class TestGroupDelete:
    @pytest.fixture(autouse=True)
    def ops(self, client: TestClient, admin_headers: dict[str, str], server: _Server) -> None:
        resp = client.post(GROUPS, json={"name": "ops", "roles": []}, headers=admin_headers)
        assert resp.status_code == 201, resp.text
        _save(server, [("group", "ops")])

    def test_takes_its_saved_objects(self, client, admin_headers, server):
        assert client.delete(f"{GROUPS}/ops", headers=admin_headers).status_code < 300

        assert _saved(server) == set()

    def test_holds_its_name_until_they_are_gone(self, app, client, admin_headers, server):
        server.down = True
        assert client.delete(f"{GROUPS}/ops", headers=admin_headers).status_code < 300

        refused = client.post(GROUPS, json={"name": "ops", "roles": []}, headers=admin_headers)
        assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")

        server.down = False
        _reconcile(app)

        assert _saved(server) == set()
        again = client.post(GROUPS, json={"name": "ops", "roles": []}, headers=admin_headers)
        assert again.status_code == 201, again.text
