#  Project:      dfe-engine
#  File:         test_repository_api.py
#  Purpose:      Repository API - preferences merge + scoped-object RBAC matrix
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Repository endpoints through the API with a fake ClickHouse client.

Covers the preferences layering (system -> org -> group -> user), the
merge-patch fast path with etags, and the scoped-object RBAC matrix
(membership reads, owner writes, org-wildcard admins, 404-not-403 hiding).
"""

import contextlib
import threading
from collections.abc import Iterator

import jwt as pyjwt
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from common.fake_repository_ch import FakeRepositoryCH
from fastapi.testclient import TestClient

from dfe_engine.api.deps import get_clickhouse_client
from dfe_engine.repository.store import RepositoryStore
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import DFESettings
from tests.support.accounts import session_token
from tests.support.org_groups import seed_org_group

PREFS = "/api/v1/repository/preferences"
OBJECTS = "/api/v1/repository/objects"
GROUPS = "/api/v1/auth/groups"
ORGS = "/api/v1/orgs"


def _headers(app, api_settings: DFESettings, username: str) -> dict[str, str]:
    """Headers for a session of *username*, made an account with no groups if it has none."""
    if app.state.account_store.get(username) is None:
        app.state.account_store.create(username, f"pw-{username}")
    token = session_token(app, api_settings, {"sub": username, "org_id": "default"})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _reset_schema_flag():
    RepositoryStore._ensured_databases.clear()
    yield
    RepositoryStore._ensured_databases.clear()


@pytest.fixture
def fake_ch(app) -> Iterator[FakeRepositoryCH]:
    # A server the engine's schema phase has already converged, which is what
    # every repository read now asserts before it runs.
    ch = FakeRepositoryCH(applied={("dfe", "repository")})
    app.dependency_overrides[get_clickhouse_client] = lambda: ch
    yield ch
    app.dependency_overrides.pop(get_clickhouse_client, None)


@pytest.fixture
def repo_setup(client: TestClient, app, fake_ch, admin_headers: dict[str, str]) -> TestClient:
    """Two orgs. Org-local admin + analyst groups in acme, analysts in globex."""
    account_store = app.state.account_store

    for org in ("acme", "globex"):
        resp = client.post(ORGS, json={"name": org}, headers=admin_headers)
        assert resp.status_code == 201, resp.text

    for username in ("orgadmin", "orguser", "globexuser"):
        if account_store.get(username) is None:
            account_store.create(username, f"pw-{username}")

    for name, roles, scope, members in (
        ("acme-ops", ["admin"], "org:acme", ["orgadmin"]),
        ("acme-analysts", ["data_analyst"], "org:acme", ["orguser"]),
        ("globex-analysts", ["data_analyst"], "org:globex", ["globexuser"]),
    ):
        seed_org_group(app=app, members=members, name=name, roles=roles, scope=scope)
    return client


# -- Preferences ----------------------------------------------


class TestPreferences:
    def test_get_empty(self, client: TestClient, fake_ch, api_settings):
        resp = client.get(PREFS, headers=_headers(client.app, api_settings, "user1"))
        assert resp.status_code == 200
        assert resp.json() == {"preferences": {}, "etag": None}

    def test_requires_auth(self, client: TestClient, fake_ch):
        assert client.get(PREFS).status_code == 401

    def test_layered_merge_and_user_patch(self, repo_setup, admin_headers, api_settings):
        client = repo_setup
        # Admin writes the system layer through the objects endpoint.
        resp = client.put(
            f"{OBJECTS}/system/-/preferences/default",
            json={"theme": "light", "brand": "hyperi"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("ETag")
        # Org layer overrides the theme for acme members.
        resp = client.put(
            f"{OBJECTS}/org/acme/preferences/default",
            json={"theme": "corporate"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text

        orguser = _headers(client.app, api_settings, "orguser")
        resp = client.get(PREFS, headers=orguser)
        assert resp.status_code == 200
        assert resp.json()["preferences"] == {"theme": "corporate", "brand": "hyperi"}
        assert resp.json()["etag"] is None  # no user layer yet

        # The theme toggle: one PATCH with a merge patch.
        resp = client.patch(PREFS, json={"theme": "dark"}, headers=orguser)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["preferences"] == {"theme": "dark", "brand": "hyperi"}
        assert body["etag"]

        resp = client.get(PREFS, headers=orguser)
        assert resp.json()["preferences"] == {"theme": "dark", "brand": "hyperi"}

        # null removes the user key -> falls back to the inherited org value.
        resp = client.patch(PREFS, json={"theme": None}, headers=orguser)
        assert resp.status_code == 200
        assert resp.json()["preferences"] == {"theme": "corporate", "brand": "hyperi"}

    def test_if_match_mismatch_412(self, client: TestClient, fake_ch, api_settings):
        user1 = _headers(client.app, api_settings, "user1")
        resp = client.patch(PREFS, json={"a": 1}, headers=user1)
        assert resp.status_code == 200
        etag = resp.json()["etag"]
        assert etag

        resp = client.patch(PREFS, json={"a": 2}, headers={**user1, "If-Match": "bogus-etag"})
        assert resp.status_code == 412
        assert resp.json()["code"] == "precondition_failed"
        assert resp.headers["ETag"] == etag

        resp = client.patch(PREFS, json={"a": 2}, headers={**user1, "If-Match": etag})
        assert resp.status_code == 200
        assert resp.json()["preferences"] == {"a": 2}

    def test_two_patches_in_flight_keep_both_keys(
        self, client: TestClient, fake_ch, api_settings, monkeypatch
    ):
        user1 = _headers(client.app, api_settings, "user1")
        # Each read waits for the other, so unserialised patches both see the old doc.
        meeting = threading.Barrier(2, timeout=1.0)
        read = fake_ch.query

        def meet(*args, **kwargs):
            result = read(*args, **kwargs)
            with contextlib.suppress(threading.BrokenBarrierError):
                meeting.wait()
            return result

        monkeypatch.setattr(fake_ch, "query", meet)
        answers: list[int] = []

        def patch(body: dict) -> None:
            answers.append(client.patch(PREFS, json=body, headers=user1).status_code)

        first = threading.Thread(target=patch, args=({"a": 1},), daemon=True)
        second = threading.Thread(target=patch, args=({"b": 2},), daemon=True)
        first.start()
        second.start()
        first.join(30)
        second.join(30)
        monkeypatch.setattr(fake_ch, "query", read)

        assert answers == [200, 200]
        assert client.get(PREFS, headers=user1).json()["preferences"] == {"a": 1, "b": 2}

    def test_prefs_size_cap_413(self, client: TestClient, app, fake_ch, api_settings):
        app.state.settings.repository.max_prefs_bytes = 32
        resp = client.patch(
            PREFS, json={"big": "x" * 100}, headers=_headers(app, api_settings, "user1")
        )
        assert resp.status_code == 413
        assert resp.json()["code"] == "payload_too_large"


# -- Objects RBAC matrix --------------------------------------


class TestObjectsRbac:
    def test_org_member_reads_own_org_object(self, repo_setup, admin_headers, api_settings):
        client = repo_setup
        resp = client.put(
            f"{OBJECTS}/org/acme/ui/welcome",
            content=b"hello acme",
            headers={**admin_headers, "Content-Type": "text/plain"},
        )
        assert resp.status_code == 200, resp.text
        resp = client.get(
            f"{OBJECTS}/org/acme/ui/welcome", headers=_headers(client.app, api_settings, "orguser")
        )
        assert resp.status_code == 200
        assert resp.content == b"hello acme"
        assert resp.headers["Content-Type"].startswith("text/plain")
        assert resp.headers.get("ETag")

    def test_cross_org_read_hidden(self, repo_setup, admin_headers, api_settings):
        client = repo_setup
        client.put(f"{OBJECTS}/org/acme/ui/welcome", content=b"hello", headers=admin_headers)
        resp = client.get(
            f"{OBJECTS}/org/acme/ui/welcome",
            headers=_headers(client.app, api_settings, "globexuser"),
        )
        assert resp.status_code == 404

    def test_cross_org_write_forbidden(self, repo_setup, api_settings):
        resp = repo_setup.put(
            f"{OBJECTS}/org/acme/ui/welcome",
            content=b"nope",
            headers=_headers(repo_setup.app, api_settings, "globexuser"),
        )
        assert resp.status_code == 403

    def test_non_admin_cannot_put_system(self, repo_setup, api_settings):
        resp = repo_setup.put(
            f"{OBJECTS}/system/-/ui/banner",
            content=b"nope",
            headers=_headers(repo_setup.app, api_settings, "user1"),
        )
        assert resp.status_code == 403

    def test_system_readable_by_anyone(self, repo_setup, admin_headers, api_settings):
        client = repo_setup
        assert (
            client.put(
                f"{OBJECTS}/system/-/ui/banner", content=b"welcome", headers=admin_headers
            ).status_code
            == 200
        )
        resp = client.get(
            f"{OBJECTS}/system/-/ui/banner", headers=_headers(client.app, api_settings, "user1")
        )
        assert resp.status_code == 200
        assert resp.content == b"welcome"

    def test_owner_rw_own_user_object(self, client: TestClient, fake_ch, api_settings):
        user1 = _headers(client.app, api_settings, "user1")
        resp = client.put(f"{OBJECTS}/user/user1/notes/todo", content=b"do it", headers=user1)
        assert resp.status_code == 200
        body = resp.json()
        assert body["scope"] == "user"
        assert body["size"] == len(b"do it")
        assert client.get(f"{OBJECTS}/user/user1/notes/todo", headers=user1).status_code == 200
        assert client.delete(f"{OBJECTS}/user/user1/notes/todo", headers=user1).status_code == 204
        assert client.get(f"{OBJECTS}/user/user1/notes/todo", headers=user1).status_code == 404

    def test_other_users_object_hidden(self, client: TestClient, fake_ch, api_settings):
        user1 = _headers(client.app, api_settings, "user1")
        user2 = _headers(client.app, api_settings, "user2")
        client.put(f"{OBJECTS}/user/user1/notes/todo", content=b"secret", headers=user1)
        assert client.get(f"{OBJECTS}/user/user1/notes/todo", headers=user2).status_code == 404
        assert (
            client.put(
                f"{OBJECTS}/user/user1/notes/todo", content=b"hack", headers=user2
            ).status_code
            == 403
        )
        assert client.delete(f"{OBJECTS}/user/user1/notes/todo", headers=user2).status_code == 403

    def test_admin_reads_other_users_object(self, repo_setup, admin_headers, api_settings):
        client = repo_setup
        client.put(
            f"{OBJECTS}/user/user1/notes/todo",
            content=b"secret",
            headers=_headers(client.app, api_settings, "user1"),
        )
        assert (
            client.get(f"{OBJECTS}/user/user1/notes/todo", headers=admin_headers).status_code == 200
        )

    def test_org_wildcard_admin_scope_fence(self, repo_setup, api_settings):
        client = repo_setup
        orgadmin = _headers(client.app, api_settings, "orgadmin")
        # Can write the own-org layer...
        assert (
            client.put(
                f"{OBJECTS}/org/acme/ui/theme", content=b"acme-theme", headers=orgadmin
            ).status_code
            == 200
        )
        # ...but not the system layer, and not another org.
        assert (
            client.put(
                f"{OBJECTS}/system/-/ui/theme", content=b"nope", headers=orgadmin
            ).status_code
            == 403
        )
        assert (
            client.put(
                f"{OBJECTS}/org/globex/ui/theme", content=b"nope", headers=orgadmin
            ).status_code
            == 403
        )

    def test_group_object_readable_by_member(self, repo_setup, admin_headers, api_settings):
        client = repo_setup
        resp = client.put(
            f"{OBJECTS}/group/acme-analysts/ui/dashboard",
            json={"layout": "grid"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        resp = client.get(
            f"{OBJECTS}/group/acme-analysts/ui/dashboard",
            headers=_headers(client.app, api_settings, "orguser"),
        )
        assert resp.status_code == 200
        assert resp.json() == {"layout": "grid"}
        # Non-member outside the owning org: hidden.
        resp = client.get(
            f"{OBJECTS}/group/acme-analysts/ui/dashboard",
            headers=_headers(client.app, api_settings, "globexuser"),
        )
        assert resp.status_code == 404

    def test_unknown_group_404(self, repo_setup, admin_headers):
        resp = repo_setup.get(f"{OBJECTS}/group/ghost/ui/dashboard", headers=admin_headers)
        assert resp.status_code == 404

    def test_list_metadata(self, repo_setup, admin_headers, api_settings):
        client = repo_setup
        client.put(f"{OBJECTS}/org/acme/ui/a", content=b"aa", headers=admin_headers)
        client.put(f"{OBJECTS}/org/acme/ui/b", content=b"bbb", headers=admin_headers)
        resp = client.get(
            f"{OBJECTS}/org/acme/ui", headers=_headers(client.app, api_settings, "orguser")
        )
        assert resp.status_code == 200
        entries = resp.json()["items"]
        assert [e["key"] for e in entries] == ["a", "b"]
        assert entries[1]["size"] == 3
        # Cross-org list is hidden too.
        resp = client.get(
            f"{OBJECTS}/org/acme/ui", headers=_headers(client.app, api_settings, "globexuser")
        )
        assert resp.status_code == 404

    def test_put_if_match_conflict_412(self, client: TestClient, fake_ch, api_settings):
        user1 = _headers(client.app, api_settings, "user1")
        resp = client.put(f"{OBJECTS}/user/user1/notes/todo", content=b"v1", headers=user1)
        etag = resp.headers["ETag"]
        resp = client.put(
            f"{OBJECTS}/user/user1/notes/todo",
            content=b"v2",
            headers={**user1, "If-Match": "stale"},
        )
        assert resp.status_code == 412
        assert resp.json()["code"] == "precondition_failed"
        assert resp.headers["ETag"] == etag
        resp = client.put(
            f"{OBJECTS}/user/user1/notes/todo",
            content=b"v2",
            headers={**user1, "If-Match": etag},
        )
        assert resp.status_code == 200


# -- Org access follows the bound account --------------------


def _session(resp) -> dict[str, str]:
    """Headers carrying the token a login or refresh answered with."""
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _org_ids_claim(resp) -> list[str]:
    claims = pyjwt.decode(resp.json()["access_token"], options={"verify_signature": False})
    return claims["org_ids"]


class TestOrgAccessComesOnlyFromTheBoundAccount:
    """A token's org_ids claim grants nothing: the orgs are the bound account's groups'."""

    @pytest.mark.parametrize(
        ("sub", "own_orgs"),
        [
            pytest.param("nobody-at-all", None, id="no-account"),
            pytest.param("globexuser", ["globex"], id="account-in-another-org"),
        ],
    )
    def test_an_org_ids_claim_reads_no_object_of_that_org(
        self, repo_setup, admin_headers, api_settings, sub, own_orgs
    ):
        client = repo_setup
        put = client.put(
            f"{OBJECTS}/org/acme/ui/welcome", content=b"acme only", headers=admin_headers
        )
        assert put.status_code == 200, put.text
        token = session_token(
            client.app, api_settings, {"sub": sub, "org_id": "default", "org_ids": ["acme"]}
        )
        headers = {"Authorization": f"Bearer {token}"}

        obj = client.get(f"{OBJECTS}/org/acme/ui/welcome", headers=headers)
        listing = client.get(f"{OBJECTS}/org/acme/ui", headers=headers)
        me = client.get("/api/v1/auth/me", headers=headers)

        if own_orgs is None:
            # A token for no account names no session at all.
            assert (obj.status_code, listing.status_code, me.status_code) == (401, 401, 401)
            return
        assert obj.status_code == 404, obj.text
        assert listing.status_code == 404, listing.text
        assert me.json()["org_ids"] == own_orgs

    def test_a_member_removed_from_the_orgs_group_loses_it_at_the_next_refresh(
        self, repo_setup, admin_headers, api_settings
    ):
        client = repo_setup
        build_secrets(api_settings.secrets).put("ch/orgs/acme", "acme-pw")
        client.put(f"{OBJECTS}/org/acme/ui/welcome", content=b"acme only", headers=admin_headers)
        login = client.post(
            "/api/v1/auth/login", json={"username": "orguser", "password": "pw-orguser"}
        )
        first = client.post("/api/v1/auth/refresh", headers=_session(login))
        assert _org_ids_claim(first) == ["acme"]
        removed = client.delete(f"{GROUPS}/acme-analysts/members/orguser", headers=admin_headers)
        assert removed.status_code == 200, removed.text

        second = client.post("/api/v1/auth/refresh", headers=_session(first))
        obj = client.get(f"{OBJECTS}/org/acme/ui/welcome", headers=_session(second))
        conn = client.get("/api/v1/hyperdx/connection", headers=_session(second))

        assert _org_ids_claim(second) == []
        assert obj.status_code == 404, obj.text
        assert conn.status_code == 403, conn.text
        assert "acme-pw" not in conn.text

    def test_a_member_moved_to_another_org_gets_that_orgs_connection(
        self, repo_setup, admin_headers, api_settings
    ):
        client = repo_setup
        secrets = build_secrets(api_settings.secrets)
        secrets.put("ch/orgs/acme", "acme-pw")
        secrets.put("ch/orgs/globex", "globex-pw")
        login = client.post(
            "/api/v1/auth/login", json={"username": "orguser", "password": "pw-orguser"}
        )
        first = client.post("/api/v1/auth/refresh", headers=_session(login))
        before = client.get("/api/v1/hyperdx/connection", headers=_session(first))
        assert before.status_code == 200, before.text
        assert before.json()["username"] == "dfe_org_acme"
        removed = client.delete(f"{GROUPS}/acme-analysts/members/orguser", headers=admin_headers)
        added = client.post(
            f"{GROUPS}/globex-analysts/members", json={"username": "orguser"}, headers=admin_headers
        )
        assert (removed.status_code, added.status_code) == (200, 200), added.text

        second = client.post("/api/v1/auth/refresh", headers=_session(first))
        after = client.get("/api/v1/hyperdx/connection", headers=_session(second))

        assert _org_ids_claim(second) == ["globex"]
        assert after.status_code == 200, after.text
        body = after.json()
        assert (body["name"], body["username"], body["password"]) == (
            "globex",
            "dfe_org_globex",
            "globex-pw",
        )


# -- Validation + size caps -----------------------------------


class TestValidation:
    def test_invalid_scope_422(self, client: TestClient, fake_ch, admin_headers):
        resp = client.get(f"{OBJECTS}/cosmic/x/ns/key", headers=admin_headers)
        assert resp.status_code == 422

    def test_the_contract_offers_exactly_the_four_scopes(self, app):
        """A generated client offers a select for scope only if the spec carries the set."""
        paths = app.openapi()["paths"]
        scope_params = [
            param
            for path, operations in paths.items()
            if path.startswith(f"{OBJECTS}/{{scope}}/")
            for operation in operations.values()
            for param in operation["parameters"]
            if param["name"] == "scope"
        ]

        assert len(scope_params) == 4
        assert all(
            param["schema"]["enum"] == ["system", "org", "group", "user"] for param in scope_params
        )

    def test_system_scope_id_must_be_dash(self, client: TestClient, fake_ch, admin_headers):
        resp = client.put(f"{OBJECTS}/system/oops/ns/key", content=b"v", headers=admin_headers)
        assert resp.status_code == 422
        resp = client.get(f"{OBJECTS}/system/oops/ns/key", headers=admin_headers)
        assert resp.status_code == 422

    @pytest.mark.parametrize("namespace", [".hidden", "bad space", "-lead", "a" * 129])
    def test_invalid_namespace_422(self, client: TestClient, fake_ch, admin_headers, namespace):
        resp = client.get(f"{OBJECTS}/system/-/{namespace}", headers=admin_headers)
        assert resp.status_code == 422

    def test_invalid_key_422(self, client: TestClient, fake_ch, admin_headers):
        resp = client.put(f"{OBJECTS}/system/-/ns/bad key", content=b"v", headers=admin_headers)
        assert resp.status_code == 422

    def test_a_trailing_newline_is_not_part_of_a_name(
        self, client: TestClient, fake_ch, admin_headers
    ):
        """``$`` matches before a final newline, so the name rule anchors on ``\\Z``."""
        listed = client.get(f"{OBJECTS}/system/-/ns%0A", headers=admin_headers)
        written = client.put(f"{OBJECTS}/system/-/ns/key%0A", content=b"v", headers=admin_headers)

        assert listed.status_code == 422, listed.text
        assert written.status_code == 422, written.text

    def test_object_size_cap_413(self, client: TestClient, app, fake_ch, admin_headers):
        app.state.settings.repository.max_object_bytes = 16
        resp = client.put(f"{OBJECTS}/system/-/ns/big", content=b"x" * 64, headers=admin_headers)
        assert resp.status_code == 413
        assert resp.json()["code"] == "payload_too_large"

    def test_delete_absent_404(self, client: TestClient, fake_ch, admin_headers):
        resp = client.delete(f"{OBJECTS}/system/-/ns/ghost", headers=admin_headers)
        assert resp.status_code == 404

    def test_default_content_type(self, client: TestClient, fake_ch, api_settings):
        user1 = _headers(client.app, api_settings, "user1")
        resp = client.put(
            f"{OBJECTS}/user/user1/blobs/raw",
            content=b"\x00\x01binary",
            headers={**user1, "Content-Type": ""},
        )
        assert resp.status_code == 200
        resp = client.get(f"{OBJECTS}/user/user1/blobs/raw", headers=user1)
        assert resp.headers["Content-Type"].startswith("application/octet-stream")
        assert resp.content == b"\x00\x01binary"


class _FailingCH(FakeRepositoryCH):
    """A server that refuses every statement, as ClickHouse does past its memory ceiling."""

    REASON = (
        "Code: 241. DB::Exception: (total) memory limit exceeded: would use 2.70 GiB "
        "(MEMORY_LIMIT_EXCEEDED), user dfe_engine_owner"
    )

    def execute(self, query: str, *args, parameters=None, **kwargs):
        raise DatabaseError(self.REASON)


class _UnreadableCH(FakeRepositoryCH):
    """A server the schema presence check cannot read."""

    def query(self, sql: str, *args, parameters=None, **kwargs):
        raise DatabaseError(_FailingCH.REASON)


class TestClickHouseFailure:
    """A ClickHouse failure is a 503 with the reason logged, never a 500."""

    @pytest.mark.parametrize(
        ("method", "url", "kwargs"),
        [
            ("get", PREFS, {}),
            ("patch", PREFS, {"json": {"theme": "dark"}}),
            ("get", f"{OBJECTS}/system/-/ns", {}),
            ("get", f"{OBJECTS}/system/-/ns/key", {}),
            ("put", f"{OBJECTS}/system/-/ns/key", {"content": b"v"}),
            ("delete", f"{OBJECTS}/system/-/ns/key", {}),
        ],
    )
    @pytest.mark.parametrize("failing", [_FailingCH, _UnreadableCH])
    def test_a_server_failure_answers_503(
        self, client: TestClient, app, admin_headers, method, url, kwargs, failing
    ):
        ch = failing(applied={("dfe", "repository")})
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        try:
            resp = getattr(client, method)(url, headers=admin_headers, **kwargs)
        finally:
            app.dependency_overrides.pop(get_clickhouse_client, None)

        assert resp.status_code == 503, resp.text
        assert resp.json()["code"] == "clickhouse_unavailable"
        assert "MEMORY_LIMIT_EXCEEDED" not in resp.text
        assert "dfe_engine_owner" not in resp.text

    def test_a_caller_error_is_still_its_own_status(self, client: TestClient, app, admin_headers):
        ch = _FailingCH(applied={("dfe", "repository")})
        app.dependency_overrides[get_clickhouse_client] = lambda: ch
        try:
            resp = client.get(f"{OBJECTS}/system/-/bad space", headers=admin_headers)
        finally:
            app.dependency_overrides.pop(get_clickhouse_client, None)

        assert resp.status_code == 422
