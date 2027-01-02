#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_saved_objects_after_delete.py
#  Purpose:      Deleting an org, group or account takes its saved objects, at once or once ClickHouse answers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import asyncio
import contextlib
import os
from collections.abc import Iterator
from typing import Any

import pytest
from common.fake_repository_ch import FakeRepositoryCH
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.api.deps import _registries, get_clickhouse_client
from dfe_engine.delete_marks import SavedObjectsLeftError
from dfe_engine.governance.ch.models import org_secret_path
from dfe_engine.orgs.credential_lock import CredentialLock
from dfe_engine.orgs.ingest_credentials import RecordNotChangedError
from dfe_engine.repository.clearer import SavedObjects
from dfe_engine.repository.store import RepositoryStore
from dfe_engine.settings import DFESettings, SeedOrg
from tests.support.accounts import session_token
from tests.support.org_groups import seed_org_group
from tests.support.reauth import create_app_without_reauth

ORGS = "/api/v1/orgs"
GROUPS = "/api/v1/auth/groups"
ACCOUNTS = "/api/v1/auth/accounts"
PASSWORD = "A-long-enough-passphrase-1"
# The deleted org's own scopes, by name, tenant id and its two groups.
ACME = [
    ("org", "acme"),
    ("org", "t-acme"),
    ("group", "acme-admins"),
    ("group", "acme-viewers"),
]
KEPT = [("org", "beta"), ("group", "beta-admins")]
# What an account's own delete takes, and what it leaves.
USERS = [("user", "carol"), ("user", "sub-9@corp"), ("user", "dave")]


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
        for scope, scope_id in [*ACME, *KEPT, ("group", "ops"), *USERS]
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

    def test_a_mark_that_cannot_be_cleared_still_answers_the_delete(
        self, app, client, admin_headers, monkeypatch
    ):
        asked = []

        def refuse(name):
            asked.append(name)
            raise OSError("Input/output error")

        monkeypatch.setattr(app.state.group_store.deletes, "remove", refuse)

        deleted = client.delete(f"{GROUPS}/ops", headers=admin_headers)

        assert deleted.status_code < 300, deleted.text
        assert app.state.group_store.get("ops") is None
        assert asked == ["ops"]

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

    def test_a_refused_delete_keeps_the_members(self, app, client, admin_headers, server):
        assert _account(client, admin_headers, "erin").status_code == 201
        added = client.post(
            f"{GROUPS}/ops/members", json={"username": "erin"}, headers=admin_headers
        )
        assert added.status_code == 200, added.text
        marks = app.state.group_store._dir / ".deleting"
        marks.write_text("in the way of the marks")

        refused = client.delete(f"{GROUPS}/ops", headers=admin_headers)

        assert (refused.status_code, refused.json()["code"]) == (500, "internal_error"), (
            refused.text
        )
        assert app.state.group_store.get("ops").members == ["erin"]
        assert "ops" in app.state.account_store.get("erin").groups

    @pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut_after_the_unlink"])
    @pytest.mark.parametrize(
        "route", [GROUPS, "/api/v1/scim/v2/Groups"], ids=["groups_api", "scim"]
    )
    def test_takes_its_sensitive_attributes(
        self, app, client, admin_headers, server, monkeypatch, route, cut
    ):
        delete = app.state.group_store.delete

        def delete_then_stop(name: str, **kwargs: Any) -> None:
            delete(name, **kwargs)
            raise OSError("interrupted")

        if cut:
            monkeypatch.setattr(app.state.group_store, "delete", delete_then_stop)
        attributes = app.state.group_sensitive_attributes._dir / "ops.yaml"
        attributes.write_bytes(b"key: [\n")

        with contextlib.suppress(OSError):
            client.delete(f"{route}/ops", headers=admin_headers)

        assert app.state.group_store.get("ops") is None
        assert not attributes.exists()


def _account(client: TestClient, headers: dict[str, str], name: str):
    body = {"username": name, "password": PASSWORD, "name": name, "groups": ["dfe-viewers"]}
    return client.post(ACCOUNTS, json=body, headers=headers)


def _account_marked(app: FastAPI, name: str) -> bool:
    return (app.state.account_store._dir / ".deleting" / name).exists()


def _sign_in(app: FastAPI, subject: str):
    """A first sign-in through the IdP, which makes the account."""
    jit = app.state.jit_provisioner
    app.state.group_store.add_member("dfe-viewers", jit.sanitise_username(subject))
    return jit.ensure_account(subject, [], "corp")


class TestAccountDelete:
    @pytest.fixture(autouse=True)
    def carol(self, client: TestClient, admin_headers: dict[str, str], server: _Server) -> None:
        for name in ("carol", "dave"):
            resp = _account(client, admin_headers, name)
            assert resp.status_code == 201, resp.text
        _save(server, [("user", "carol"), ("user", "dave")])

    def test_takes_its_sensitive_attributes(self, app, client, admin_headers, server):
        app.state.account_sensitive_attributes.put("carol", {"key": "value"})

        assert client.delete(f"{ACCOUNTS}/carol", headers=admin_headers).status_code == 204

        assert app.state.account_sensitive_attributes.get("carol") == {}

    @pytest.mark.parametrize("fails", ["group_write", "account_unlink"])
    def test_a_failed_one_leaves_the_account_as_it_was(
        self, app, client, admin_headers, server, monkeypatch, fails
    ):
        groups, accounts = app.state.group_store, app.state.account_store
        for name in ("aa-first", "zz-last"):
            made = client.post(GROUPS, json={"name": name, "roles": []}, headers=admin_headers)
            assert made.is_success, made.text
            groups.add_member(name, "carol")
        app.state.account_sensitive_attributes.put("carol", {"key": "value"})
        before = accounts.get("carol")
        remove = groups.remove_member

        def refuse_last(name: str, *args: Any, **kwargs: Any) -> None:
            if name == "zz-last":
                raise OSError("read-only")
            remove(name, *args, **kwargs)

        def refuse(*_args: Any) -> None:
            raise OSError("read-only")

        if fails == "group_write":
            monkeypatch.setattr(groups, "remove_member", refuse_last)
        else:
            monkeypatch.setattr(accounts, "_unlink", refuse)

        assert client.delete(f"{ACCOUNTS}/carol", headers=admin_headers).status_code == 500

        assert accounts.get("carol") == before
        for name in ("aa-first", "dfe-viewers", "zz-last"):
            assert "carol" in groups.get(name).members
        assert app.state.account_sensitive_attributes.get("carol") == {"key": "value"}

    def test_one_cut_short_leaves_no_group_listing_the_name(
        self, app, client, admin_headers, server, monkeypatch
    ):
        cut: list[bool] = []

        def cut_short(*_args: Any) -> None:
            cut.append(True)
            raise OSError("interrupted")

        monkeypatch.setattr("dfe_engine.api.v1.accounts.delete_link_records", cut_short)
        app.state.account_sensitive_attributes.put("carol", {"key": "value"})

        with contextlib.suppress(OSError):
            client.delete(f"{ACCOUNTS}/carol", headers=admin_headers)

        assert cut
        assert app.state.account_sensitive_attributes.get("carol") == {}
        assert app.state.account_store.get("carol") is None
        assert "carol" not in app.state.group_store.get("dfe-viewers").members

    def test_takes_its_saved_objects(self, app, client, admin_headers, server):
        assert client.delete(f"{ACCOUNTS}/carol", headers=admin_headers).status_code == 204
        _reconcile(app)

        assert _saved(server) == {("user", "dave")}
        assert not _account_marked(app, "carol")

    def test_holds_its_name_until_they_are_gone(self, app, client, admin_headers, server):
        server.down = True
        assert client.delete(f"{ACCOUNTS}/carol", headers=admin_headers).status_code == 204
        assert _account_marked(app, "carol")

        refused = _account(client, admin_headers, "carol")
        assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")
        assert app.state.account_store.get("carol") is None

        server.down = False
        created = _account(client, admin_headers, "carol")

        assert created.status_code == 201, created.text
        assert _saved(server) == {("user", "dave")}
        assert not _account_marked(app, "carol")

    def test_the_reconcile_takes_them_once_clickhouse_answers(
        self, app, client, admin_headers, server
    ):
        server.down = True
        assert client.delete(f"{ACCOUNTS}/carol", headers=admin_headers).status_code == 204

        server.down = False
        _reconcile(app)

        assert _saved(server) == {("user", "dave")}
        assert not _account_marked(app, "carol")

    def test_a_first_sign_in_waits_for_what_its_subject_saved(self, app, server):
        account = _sign_in(app, "sub-9@corp")
        _save(server, [("user", "sub-9@corp")])
        server.down = True
        app.state.account_store.delete(account.username)

        with pytest.raises(SavedObjectsLeftError):
            _sign_in(app, "sub-9@corp")
        assert app.state.account_store.get(account.username) is None

        server.down = False
        _sign_in(app, "sub-9@corp")

        assert ("user", "sub-9@corp") not in _saved(server)

    def test_an_id_another_account_goes_by_is_left(self, app, client, admin_headers, server):
        app.state.account_store.update("carol", subject="dave")

        assert client.delete(f"{ACCOUNTS}/carol", headers=admin_headers).status_code == 204
        _reconcile(app)

        assert _saved(server) == {("user", "dave")}

    def test_an_org_delete_takes_its_accounts_objects(self, app, client, admin_headers, server):
        assert _create(client, admin_headers, "acme").status_code == 201
        app.state.account_store.update("carol", org="acme")

        assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204
        _reconcile(app)

        assert _saved(server) == {("user", "dave")}


@pytest.mark.usefixtures("orgs")
class TestDroppedTenantId:
    """An org update that drops a tenant id takes what was saved under it."""

    def _drop(self, client: TestClient, headers: dict[str, str]):
        resp = client.put(f"{ORGS}/acme", json={"org_ids": ["t-two"]}, headers=headers)
        assert resp.status_code == 200, resp.text

    @pytest.mark.parametrize("down", [False, True], ids=["clickhouse up", "clickhouse down"])
    def test_takes_what_was_saved_under_it(self, down, app, client, admin_headers, server):
        server.down = down
        self._drop(client, admin_headers)

        server.down = False
        _reconcile(app)

        assert _saved(server) == {*ACME, *KEPT} - {("org", "t-acme")}
        assert not _marked(app)

    def test_no_org_takes_it_until_that_is_gone(self, app, client, admin_headers, server):
        server.down = True
        self._drop(client, admin_headers)

        refused = _create(client, admin_headers, "gamma", "t-acme")

        assert refused.status_code == 503, refused.text
        assert app.state.org_registry.get("gamma") is None

    def test_a_mark_the_disk_refuses_is_503_and_changes_nothing(
        self, app, client, admin_headers, server
    ):
        # A file where the marks folder belongs, so the disk takes no mark.
        (app.state.org_registry._dir / ".deleting").write_text("", encoding="utf-8")

        resp = client.put(f"{ORGS}/acme", json={"org_ids": ["t-two"]}, headers=admin_headers)

        assert resp.status_code == 503, resp.text
        assert "was not changed" in resp.json()["detail"]
        assert app.state.org_registry.get("acme").org_ids == ["t-acme"]

    def test_an_update_waits_for_another_engines(
        self, app, client, admin_headers, server, audit_events
    ):
        other = CredentialLock(app.state.org_registry._dir / ".update.lock")
        app.state.org_update_lock = CredentialLock(
            other._path, timeout_seconds=0.1, guards=app.state.org_update_lock._guards
        )

        with other:
            held = client.put(f"{ORGS}/acme", json={"org_ids": ["t-two"]}, headers=admin_headers)

        assert held.status_code == 503, held.text
        assert "the organisations busy" in [event["event"] for event in audit_events]
        assert app.state.org_registry.get("acme").org_ids == ["t-acme"]
        self._drop(client, admin_headers)

    def test_a_delete_that_follows_still_takes_it(self, app, client, admin_headers, server):
        server.down = True
        self._drop(client, admin_headers)
        assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204

        server.down = False
        _reconcile(app)

        assert _saved(server) == set(KEPT)

    def test_a_refused_delete_keeps_it_marked(
        self, app, client, admin_headers, server, monkeypatch
    ):
        server.down = True
        self._drop(client, admin_headers)

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise RecordNotChangedError("Org 'acme' not removed")

        monkeypatch.setattr(app.state.org_registry, "delete", refuse)
        assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 503

        server.down = False
        _reconcile(app)

        assert _saved(server) == {*ACME, *KEPT} - {("org", "t-acme")}

    def test_it_waits_while_an_org_file_does_not_load(self, app, client, admin_headers, server):
        server.down = True
        self._drop(client, admin_headers)
        (app.state.org_registry._dir / "broken.yaml").write_text("[", encoding="utf-8")

        server.down = False
        finished = app.state.org_lifecycle.finish_marked_deletes(removed=[])

        assert finished.errors
        assert _saved(server) == {*ACME, *KEPT}
        assert _marked(app)

    def test_marks_of_another_kind_that_do_not_read_hold_nothing_up(
        self, app, client, admin_headers, server, monkeypatch
    ):
        server.down = True
        self._drop(client, admin_headers)

        def unread() -> list[str]:
            raise SavedObjectsLeftError("the deleted accounts")

        monkeypatch.setattr(app.state.group_store.deletes, "names", unread)

        server.down = False
        finished = app.state.org_lifecycle.finish_marked_deletes(removed=[])

        assert finished.errors == [
            "the group delete marks can't be read; the engine log has the reason"
        ]
        assert _saved(server) == {*ACME, *KEPT} - {("org", "t-acme")}


@pytest.mark.usefixtures("orgs")
def test_a_broken_org_file_keeps_what_its_org_may_hold(app, client, admin_headers, server):
    """A hand edit gives a live org a deleted org's tenant id, and the file then breaks."""
    server.down = True
    assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204
    path = app.state.org_registry._dir / "beta.yaml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("- beta", "- beta\n- t-acme") + "x: [", encoding="utf-8")

    server.down = False
    finished = app.state.org_lifecycle.finish_marked_deletes(removed=[])

    assert finished.errors
    # The deleted org's groups have gone whatever the files say, so theirs may be cleared.
    assert {("org", "acme"), ("org", "t-acme"), ("org", "beta")} <= _saved(server)
    assert _marked(app)


@pytest.mark.usefixtures("orgs")
def test_a_password_that_stays_keeps_the_delete_marked(
    app, client, admin_headers, api_settings: DFESettings, server, monkeypatch
):
    secrets = app.state.dfe_secrets
    secrets.create(org_secret_path("acme"), "old-password")
    backend = type(secrets)
    real = backend.delete

    def refuse(self, path: str, *args: Any, **kwargs: Any):
        if path.startswith("ch/"):
            raise PermissionError("no delete")
        return real(self, path, *args, **kwargs)

    monkeypatch.setattr(backend, "delete", refuse)
    assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204
    assert _marked(app)
    api_settings.orgs.seed_orgs = [SeedOrg(name="acme")]
    _registries.clear()
    again = create_app_without_reauth(settings=api_settings)
    with TestClient(again):
        assert again.state.org_registry.get("acme") is None
    _registries.clear()

    monkeypatch.setattr(backend, "delete", real)
    _reconcile(app)

    assert not secrets.exists(org_secret_path("acme"))
    assert not _marked(app)


@pytest.mark.usefixtures("orgs")
def test_junk_beside_the_marks_does_not_stop_a_delete_finishing(app, client, admin_headers, server):
    server.down = True
    assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204
    marks = app.state.org_registry._dir / ".deleting"
    (marks / ".nfs0001").touch()
    (marks / "Folder").mkdir()
    (marks / "Bad").write_bytes(b"\xff\xfe")

    server.down = False
    _reconcile(app)

    assert _saved(server) == set(KEPT)
    assert not _marked(app)
    # One named like a record is a mark that can't be read, so no org takes a new id past it.
    assert _create(client, admin_headers, "gamma").status_code == 503
    (marks / "Bad").unlink()
    (marks / "Folder").rmdir()
    assert _create(client, admin_headers, "gamma").status_code == 201


@pytest.mark.usefixtures("orgs")
def test_an_update_over_a_damaged_key_file_is_503_naming_it(app, client, admin_headers, server):
    server.down = True
    assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204
    app.state.saved_objects_reconcile.close(5)  # its retry would race the update
    server.down = False
    (app.state.api_key_store._keys_dir / "zero.yaml").write_bytes(b"")

    refused = client.put(
        f"{ORGS}/beta", json={"org_ids": ["beta", "t-acme"]}, headers=admin_headers
    )

    assert refused.status_code == 503, refused.text
    assert "zero.yaml" in refused.json()["detail"]
    assert app.state.org_registry.get("beta").org_ids == ["beta"]


def test_no_create_clears_on_the_event_loop(app, client, admin_headers, server, monkeypatch):
    """Each clears in a thread, so a ClickHouse that is slow to fail holds up nothing else."""
    cleared: list[str] = []
    on_loop: list[str] = []
    real = SavedObjects.__call__

    def clear(self, scope: str, scope_id: str) -> None:
        cleared.append(scope_id)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            on_loop.append(scope_id)
        real(self, scope, scope_id)

    group = {"name": "ops", "roles": []}
    scim = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": "carol"}
    scim_group = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
        "displayName": "crew",
    }
    assert client.post(GROUPS, json=group, headers=admin_headers).status_code == 201
    crew = {"name": "crew", "roles": []}
    assert client.post(GROUPS, json=crew, headers=admin_headers).status_code == 201
    assert _account(client, admin_headers, "carol").status_code == 201
    server.down = True
    for url in (f"{GROUPS}/ops", f"{GROUPS}/crew", f"{ACCOUNTS}/carol"):
        assert client.delete(url, headers=admin_headers).status_code < 300
    app.state.saved_objects_reconcile.close(5)
    server.down = False
    monkeypatch.setattr(SavedObjects, "__call__", clear)

    made = [
        client.post(GROUPS, json=group, headers=admin_headers),
        client.post("/api/v1/scim/v2/Groups", json=scim_group, headers=admin_headers),
        client.post("/api/v1/scim/v2/Users", json=scim, headers=admin_headers),
    ]

    assert [resp.status_code for resp in made] == [201, 201, 201], [r.text for r in made]
    assert {"ops", "crew", "carol"} <= set(cleared)
    assert on_loop == []


@pytest.mark.parametrize(
    ("url", "deleted", "body"),
    [
        (
            "/api/v1/scim/v2/Users",
            f"{ACCOUNTS}/carol",
            {
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                "userName": "carol",
            },
        ),
        (
            "/api/v1/scim/v2/Groups",
            f"{GROUPS}/crew",
            {
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
                "displayName": "crew",
            },
        ),
    ],
)
def test_a_scim_create_of_a_name_still_being_cleared_answers_a_scim_error(
    app, client, admin_headers, server, url: str, deleted: str, body: dict
) -> None:
    crew = {"name": "crew", "roles": []}
    assert client.post(GROUPS, json=crew, headers=admin_headers).status_code == 201
    assert _account(client, admin_headers, "carol").status_code == 201
    server.down = True
    assert client.delete(deleted, headers=admin_headers).status_code < 300

    made = client.post(url, json=body, headers=admin_headers)

    assert made.status_code == 503, made.text
    assert made.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]


@pytest.mark.parametrize(("what", "another"), [("acme", 503), ("carol", 201)])
def test_a_mark_that_cannot_be_read_holds_the_name_its_file_has(
    what, another, app, client, admin_headers, server
):
    if what == "acme":
        assert _create(client, admin_headers, "acme").status_code == 201
        records, url = app.state.org_registry._dir, f"{ORGS}/acme"
        make = lambda name: _create(client, admin_headers, name)  # noqa: E731
    else:
        assert _account(client, admin_headers, "carol").status_code == 201
        records, url = app.state.account_store._dir, f"{ACCOUNTS}/carol"
        make = lambda name: _account(client, admin_headers, name)  # noqa: E731
    server.down = True
    assert client.delete(url, headers=admin_headers).status_code == 204
    (records / ".deleting" / what).write_bytes(b"\xff\xfe")
    server.down = False
    _reconcile(app)

    refused = make(what)

    assert (refused.status_code, refused.json()["code"]) == (503, "service_unavailable")
    # A new org takes an id the unread mark may have noted, and a new account takes none.
    assert make("gamma").status_code == another


def test_no_org_takes_a_new_tenant_id_while_a_mark_cannot_be_read(
    app, client, admin_headers, server
):
    assert _create(client, admin_headers, "acme", "t-acme").status_code == 201
    assert _create(client, admin_headers, "beta").status_code == 201
    server.down = True
    assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 204
    mark = app.state.org_registry._dir / ".deleting" / "acme"
    noted = mark.read_bytes()
    mark.write_bytes(b"\xff\xfe")
    server.down = False

    def widen():
        body = {"org_ids": ["beta", "t-acme"]}
        return client.put(f"{ORGS}/beta", json=body, headers=admin_headers)

    refused = [_create(client, admin_headers, "gamma", "t-acme"), widen()]
    renamed = client.put(f"{ORGS}/beta", json={"display_name": "B"}, headers=admin_headers)

    assert [r.status_code for r in refused] == [503, 503], [r.text for r in refused]
    assert "repository table" in refused[0].json()["detail"]
    assert renamed.status_code == 200, renamed.text
    assert app.state.org_registry.get("gamma") is None

    mark.write_bytes(noted)
    assert widen().status_code == 200


@pytest.mark.parametrize(
    "damage",
    [
        "\nenabled: [",
        "\nenabled: sometimes",
        pytest.param(
            None,
            id="mode-0",
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file"),
        ),
    ],
)
def test_an_account_whose_file_does_not_load_can_be_deleted(
    damage, app, client, admin_headers, server
):
    assert _account(client, admin_headers, "carol").status_code == 201
    store = app.state.account_store
    store.create("corp-sub-9", "")
    store.update("corp-sub-9", linked_to="carol", external=True)
    path = store._dir / "carol.yaml"
    text = path.read_text(encoding="utf-8").replace("enabled: true", "enabled_was: true")
    if damage is None:
        path.chmod(0o000)
    else:
        path.write_text(text + damage, encoding="utf-8")
    _save(server, [("user", "carol")])

    resp = client.delete(f"{ACCOUNTS}/carol", headers=admin_headers)

    assert resp.status_code == 204, resp.text
    assert not path.exists()
    assert store.get("corp-sub-9") is None
    assert "carol" not in app.state.group_store.get("dfe-viewers").members
    _reconcile(app)
    assert ("user", "carol") not in _saved(server)


def test_only_a_caller_reaching_every_org_deletes_a_damaged_account(
    app, client, admin_headers, api_settings, server
):
    assert _create(client, admin_headers, "acme").status_code == 201
    store = app.state.account_store
    store.create("acme-admin", PASSWORD)
    seed_org_group(
        app=app, members=["acme-admin"], name="acme-ops", roles=["admin"], scope="org:acme"
    )
    token = session_token(app, api_settings, {"sub": "acme-admin", "org_id": "default"})
    (store._dir / "carol.yaml").write_text("enabled: [", encoding="utf-8")

    resp = client.delete(f"{ACCOUNTS}/carol", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 404, resp.text
    assert (store._dir / "carol.yaml").exists()


@pytest.mark.usefixtures("orgs")
def _replace_org(state, name: str, org_ids: list[str]) -> None:
    """Delete acme and make org *name* holding *org_ids*."""
    state.org_registry.delete("acme")
    state.org_registry.create(name, org_ids)


@pytest.mark.usefixtures("orgs")
@pytest.mark.parametrize(
    ("scope", "scope_id", "meanwhile"),
    [
        ("org", "acme", lambda state: state.org_registry.delete("acme")),
        ("group", "beta-admins", lambda state: state.group_store.delete("beta-admins")),
        ("org", "acme", lambda state: _replace_org(state, "acme", ["t-acme"])),
        ("org", "t-acme", lambda state: _replace_org(state, "gamma", ["t-acme"])),
        ("group", "acme-admins", lambda state: _replace_org(state, "acme", ["t-acme"])),
    ],
    ids=["org", "group", "org-remade", "tenant-id-taken", "group-of-an-org-remade"],
)
def test_a_write_its_owner_is_deleted_under_leaves_nothing(
    scope, scope_id, meanwhile, app, client, admin_headers, server, monkeypatch
):
    put = RepositoryStore.put

    def put_after_the_delete(store, *args: Any, **kwargs: Any):
        meanwhile(app.state)
        return put(store, *args, **kwargs)

    monkeypatch.setattr(RepositoryStore, "put", put_after_the_delete)
    monkeypatch.setitem(app.dependency_overrides, get_clickhouse_client, lambda: server)
    url = f"/api/v1/repository/objects/{scope}/{scope_id}/notes/late"

    resp = client.put(url, content=b"{}", headers=admin_headers)

    assert resp.status_code == 404, resp.text
    assert not RepositoryStore(server).list(scope, scope_id, "notes")


@pytest.mark.usefixtures("orgs")
def test_taking_a_late_write_back_leaves_the_next_holders_own(
    app, client, admin_headers, server, monkeypatch
):
    put = RepositoryStore.put

    def put_then_the_next_holders(store, *args: Any, **kwargs: Any):
        meta = put(store, *args, **kwargs)
        _replace_org(app.state, "acme", ["t-acme"])
        put(store, "org", "acme", "notes", "late", b"theirs", "text/plain", "them")
        return meta

    monkeypatch.setattr(RepositoryStore, "put", put_then_the_next_holders)
    monkeypatch.setitem(app.dependency_overrides, get_clickhouse_client, lambda: server)

    resp = client.put(
        "/api/v1/repository/objects/org/acme/notes/late", content=b"mine", headers=admin_headers
    )

    assert resp.status_code == 404, resp.text
    stored = RepositoryStore(server).get("org", "acme", "notes", "late")
    assert stored is not None
    assert stored["value"] == b"theirs"


@pytest.mark.usefixtures("orgs")
def test_a_write_to_an_org_being_deleted_keeps_what_it_holds(
    app, client, admin_headers, server, monkeypatch
):
    monkeypatch.setitem(app.dependency_overrides, get_clickhouse_client, lambda: server)
    url = "/api/v1/repository/objects/org/acme/notes/kept"
    assert client.put(url, content=b"v1", headers=admin_headers).status_code == 200

    with app.state.org_registry.deleting("acme"):
        resp = client.put(url, content=b"v2", headers=admin_headers)

    assert resp.status_code == 404, resp.text
    stored = RepositoryStore(server).get("org", "acme", "notes", "kept")
    assert stored is not None
    assert stored["value"] == b"v1"


@pytest.mark.usefixtures("orgs")
def test_a_write_under_a_delete_that_is_refused_is_kept(
    app, client, admin_headers, server, monkeypatch
):
    put = RepositoryStore.put
    url = "/api/v1/repository/objects/org/acme/notes/kept"
    monkeypatch.setitem(app.dependency_overrides, get_clickhouse_client, lambda: server)

    with contextlib.ExitStack() as delete:

        def put_as_a_delete_starts(store, *args: Any, **kwargs: Any):
            delete.enter_context(app.state.org_registry.deleting("acme"))
            return put(store, *args, **kwargs)

        monkeypatch.setattr(RepositoryStore, "put", put_as_a_delete_starts)
        resp = client.put(url, content=b"v2", headers=admin_headers)

    assert resp.status_code == 200, resp.text
    stored = RepositoryStore(server).get("org", "acme", "notes", "kept")
    assert stored is not None
    assert stored["value"] == b"v2"
