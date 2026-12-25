#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_account_crud.py
#  Purpose:      Tests for account CRUD REST endpoints
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for POST/GET/PUT/DELETE /api/v1/auth/accounts endpoints."""

import json
import re
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.auth.accounts import Account, AccountStore, LinkedIdentity
from dfe_engine.auth.bootstrap import MIN_ADMIN_PASSWORD_LENGTH
from tests.support.accounts import session_token
from tests.support.racing_stores import RacingAccountStore

_PASSWORD = secrets.token_urlsafe(16)

# One character past the 254 an address may have.
_TOO_LONG_EMAIL = f"{'a' * 243}@example.com"


class _FaultingAccountStore(AccountStore):
    """A real account store whose create fails with a ValueError that says nothing about the name."""

    def create(self, username: str, password: str, **_fields: object) -> Account:
        """Fail the create as a storage fault would."""
        raise ValueError("store fault")


def _short_password() -> str:
    return secrets.token_urlsafe(16)[: MIN_ADMIN_PASSWORD_LENGTH - 1]


class TestCreateAccount:
    """POST /api/v1/auth/accounts"""

    def test_create_account(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "newuser",
                "password": _PASSWORD,
                "email": "newuser@example.com",
                "groups": ["dfe-viewers"],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["username"] == "newuser"
        assert data["enabled"] is True
        assert data["blocked"] is False
        assert data["disabled_at"] == ""
        assert data["blocked_at"] == ""
        assert data["groups"] == ["dfe-viewers"]
        assert "password_hash" not in data
        assert data["email"] == "newuser@example.com"
        assert data["phone"] == ""
        assert data["name"] == "Test User"

        group = client.get("/api/v1/auth/groups/dfe-viewers", headers=admin_headers)
        assert "newuser" in group.json()["members"]

    def test_create_account_with_contact_fields(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "username": "with-contact",
                "password": _PASSWORD,
                "email": "with-contact@example.com",
                "phone": "+15551212",
                "name": "With Contact",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["email"] == "with-contact@example.com"
        assert data["phone"] == "+15551212"
        assert data["name"] == "With Contact"

        got = client.get("/api/v1/auth/accounts/with-contact", headers=admin_headers)
        assert got.status_code == 200
        assert got.json()["email"] == "with-contact@example.com"
        assert got.json()["phone"] == "+15551212"
        assert got.json()["name"] == "With Contact"

    def test_create_without_an_email(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "no-email",
                "password": _PASSWORD,
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201
        assert resp.json()["email"] == ""

    def test_create_with_an_empty_email(self, client, admin_headers):
        # An optional field nobody filled in posts as the empty string, which
        # says what leaving the key out says.
        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "empty-email",
                "password": _PASSWORD,
                "email": "",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201
        assert resp.json()["email"] == ""

    @pytest.mark.parametrize(
        ("field", "value", "status"),
        [
            ("email", _TOO_LONG_EMAIL, 422),
            ("name", "n" * 257, 422),
            ("name", "n" * 256, 201),
            ("phone", "1" * 65, 422),
            ("phone", "1" * 64, 201),
        ],
        ids=["email-over", "name-over", "name-at-cap", "phone-over", "phone-at-cap"],
    )
    def test_a_contact_field_is_held_to_its_cap(self, client, admin_headers, field, value, status):
        body = {
            "groups": ["dfe-viewers"],
            "name": "Test User",
            "username": f"long-{field}-{len(value)}",
            "password": _PASSWORD,
        }
        resp = client.post(
            "/api/v1/auth/accounts", json={**body, field: value}, headers=admin_headers
        )
        assert resp.status_code == status, resp.text
        if status == 422:
            assert [e["field"] for e in resp.json()["errors"]] == [field]

    def test_create_with_email_only(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "email-only",
                "password": _PASSWORD,
                "email": "only@example.com",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["email"] == "only@example.com"
        assert data["phone"] == ""
        assert data["name"] == "Test User"

    @pytest.mark.parametrize(
        "body",
        [{}, {"name": ""}, {"name": "   "}],
        ids=["missing", "empty", "blank"],
    )
    def test_a_missing_or_blank_name_is_refused(self, app, client, admin_headers, body):
        resp = client.post(
            "/api/v1/auth/accounts",
            json={"groups": ["dfe-viewers"], "password": _PASSWORD, "username": "nameless", **body},
            headers=admin_headers,
        )
        assert (resp.status_code, [e["field"] for e in resp.json()["errors"]]) == (422, ["name"])
        assert app.state.account_store.get("nameless") is None

    @pytest.mark.parametrize("body", [{}, {"groups": []}], ids=["missing", "empty"])
    def test_an_account_without_a_group_is_refused(self, app, client, admin_headers, body):
        resp = client.post(
            "/api/v1/auth/accounts",
            json={"name": "Test User", "password": _PASSWORD, "username": "groupless", **body},
            headers=admin_headers,
        )
        assert (resp.status_code, [e["field"] for e in resp.json()["errors"]]) == (422, ["groups"])
        assert app.state.account_store.get("groupless") is None

    def test_create_duplicate_returns_409(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "dupuser",
                "password": _PASSWORD,
                "email": "dupuser@example.com",
            },
            headers=admin_headers,
        )
        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "dupuser",
                "password": secrets.token_urlsafe(16),
                "email": "dupuser@example.com",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"

    def test_a_name_taken_after_the_lookup_is_still_a_409(self, app, client, admin_headers):
        """Another replica creates the account between this request's lookup and its create."""
        replica = app.state.account_store
        replica.create("racer", _PASSWORD)
        app.state.account_store = RacingAccountStore(replica._dir, blind_to="racer")

        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "racer",
                "password": secrets.token_urlsafe(16),
                "groups": ["dfe-viewers"],
            },
            headers=admin_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict"
        assert replica.verify_password("racer", _PASSWORD)
        assert "racer" not in app.state.group_store.get("dfe-viewers").members

    @pytest.mark.parametrize("username", ["../evil", "with space", "a" * 129])
    def test_a_name_no_account_can_have_is_a_422(self, app, client, admin_headers, username):
        before = [a.username for a in app.state.account_store.list()]

        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": username,
                "password": _PASSWORD,
                "groups": ["dfe-viewers"],
            },
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "validation_error"
        assert [a.username for a in app.state.account_store.list()] == before
        assert username not in app.state.group_store.get("dfe-viewers").members

    def test_a_password_longer_than_the_hash_takes_is_a_422(self, app, client, admin_headers):
        """bcrypt refuses more than 72 bytes rather than silently truncating."""
        password = "x" * 73

        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "long-pw",
                "password": password,
            },
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert password not in resp.text
        assert app.state.account_store.get("long-pw") is None

    def test_a_store_fault_is_not_answered_as_a_bad_request(self, app, client, admin_headers):
        """Only the name rule makes a store refusal the caller's fault. Anything else is the server's."""
        app.state.account_store = _FaultingAccountStore(app.state.account_store._dir)

        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "fine-name",
                "password": _PASSWORD,
            },
            headers=admin_headers,
        )

        assert resp.status_code == 500, resp.text

    def test_create_missing_fields_returns_422(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/accounts",
            json={},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_a_password_under_the_floor_is_refused(self, client, app, admin_headers):
        short = _short_password()
        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "short-pw",
                "password": short,
                "groups": ["dfe-viewers"],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["errors"][0]["field"] == "password"
        assert str(MIN_ADMIN_PASSWORD_LENGTH) in resp.json()["errors"][0]["detail"]
        assert short not in resp.text
        assert app.state.account_store.get("short-pw") is None


# What the console's CreateAccountForm posts. The setup wizard creates the first
# user with it, so a field required beyond these leaves a fresh deployment with
# no way into its own console.
CONSOLE_CREATE_FIELDS = {"groups", "name", "password", "username"}


class TestConsoleCreatePayload:
    """The console's payload and the engine's model, held together by a test.

    Nothing else notices the two drifting apart: the console is released from
    another repo, and the engine sees only the 422 it answers with.
    """

    def test_the_console_payload_creates_an_account(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "wizard-first-user",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert resp.status_code == 201

    def test_no_field_outside_that_payload_is_required(self):
        from dfe_engine.api.v1.accounts import CreateAccountRequest

        required = {
            name for name, field in CreateAccountRequest.model_fields.items() if field.is_required()
        }
        assert required <= CONSOLE_CREATE_FIELDS


class TestListAccounts:
    """GET /api/v1/auth/accounts"""

    def test_list_accounts(self, client, admin_headers):
        resp = client.get("/api/v1/auth/accounts", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()["items"]
        assert isinstance(data, list)
        names = {a["username"] for a in data}
        assert "viewer" in names
        assert "admin" not in names
        # No password hashes leaked
        for account in data:
            assert "password_hash" not in account
            assert "email" in account
            assert "phone" in account
            assert "name" in account

    def test_list_search_matches_name_and_email(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "username": "search-me",
                "password": _PASSWORD,
                "email": "needle@example.com",
                "name": "Findable Person",
            },
            headers=admin_headers,
        )
        by_email = client.get(
            "/api/v1/auth/accounts",
            params={"search": "needle@example.com"},
            headers=admin_headers,
        )
        assert by_email.status_code == 200
        assert any(a["username"] == "search-me" for a in by_email.json()["items"])

        by_name = client.get(
            "/api/v1/auth/accounts",
            params={"search": "Findable Person"},
            headers=admin_headers,
        )
        assert by_name.status_code == 200
        assert any(a["username"] == "search-me" for a in by_name.json()["items"])

    def test_list_filters_by_oidc_id(self, client, admin_headers, app):
        store = app.state.account_store
        store.create("oidc-alice", "")
        store.update("oidc-alice", oidc_id="entra", email="alice@corp.com")
        store.create("oidc-bob", "")
        store.update("oidc-bob", oidc_id="okta", email="bob@corp.com")
        # A local account signing in through entra only by a linked sign-in.
        store.create("linked-carol", "")
        store.update(
            "linked-carol",
            identities=[LinkedIdentity(key="carol-entra", provider="entra", subject="carol")],
        )

        exact = client.get(
            "/api/v1/auth/accounts",
            params={"oidc_id": "entra"},
            headers=admin_headers,
        )
        assert exact.status_code == 200
        rows = {a["username"]: a for a in exact.json()["items"]}
        assert set(rows) == {"linked-carol", "oidc-alice"}
        assert rows["oidc-alice"]["oidc_id"] == "entra"

        # Free-text search stays on username/name/email only.
        searched = client.get(
            "/api/v1/auth/accounts",
            params={"search": "okta"},
            headers=admin_headers,
        )
        assert searched.status_code == 200
        assert all(a["username"] != "oidc-bob" for a in searched.json()["items"])

    @pytest.mark.parametrize(
        ("org", "expected"),
        [("acme", {"org-alice"}), ("", {"no-org-carol"})],
        ids=["an_org_lists_its_accounts", "empty_lists_the_accounts_bound_to_none"],
    )
    def test_list_filters_by_org(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        org: str,
        expected: set[str],
    ):
        store = app.state.account_store
        for username, account_org in (
            ("org-alice", "acme"),
            ("org-bob", "globex"),
            ("no-org-carol", ""),
        ):
            store.create(username=username, password="")
            store.update(username=username, org=account_org)
        page = client.get(
            "/api/v1/auth/accounts",
            headers=admin_headers,
            params={"limit": 100, "org": org},
        ).json()
        listed = {item["username"] for item in page["items"]}
        assert listed & {"org-alice", "org-bob", "no-org-carol"} == expected

    def test_list_orders_root_accounts_first_then_by_org(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient
    ):
        store = app.state.account_store
        for username, account_org in (
            ("order-zed", "globex"),
            ("order-amy", "acme"),
            ("order-root-b", ""),
            ("order-root-a", ""),
        ):
            store.create(username=username, password="")
            store.update(username=username, org=account_org)
        page = client.get(
            "/api/v1/auth/accounts",
            headers=admin_headers,
            params={"limit": 100, "order_by": "org"},
        ).json()
        listed = [item["username"] for item in page["items"]]
        assert [name for name in listed if name.startswith("order-")] == [
            "order-root-a",
            "order-root-b",
            "order-amy",
            "order-zed",
        ]

    @pytest.mark.parametrize(
        ("roles", "scope", "expected"),
        [
            (["admin"], "system", True),
            (["admin"], "org:acme", False),
            (["data_viewer"], "system", False),
        ],
        ids=[
            "a_system_admin_group_makes_an_admin",
            "an_org_admin_group_does_not",
            "a_group_without_the_admin_role_does_not",
        ],
    )
    def test_admin_flag(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        roles: list[str],
        scope: str,
        expected: bool,
    ):
        app.state.account_store.create(username="flag-kim", password="")
        app.state.group_store.create(
            members=["flag-kim"], name="flag-group", roles=roles, scope=scope
        )
        body = client.get("/api/v1/auth/accounts/flag-kim", headers=admin_headers).json()
        assert body["admin"] is expected

    def test_list_blocked_omitted_returns_all(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "listed-blocked",
                "password": _PASSWORD,
                "email": "lb@example.com",
            },
            headers=admin_headers,
        )
        client.put(
            "/api/v1/auth/accounts/listed-blocked",
            json={"blocked": True},
            headers=admin_headers,
        )
        resp = client.get("/api/v1/auth/accounts", headers=admin_headers)
        assert resp.status_code == 200
        names = {a["username"] for a in resp.json()["items"]}
        assert "listed-blocked" in names
        assert "viewer" in names
        assert "admin" not in names

    def test_list_blocked_true_returns_only_blocked(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "only-blocked",
                "password": _PASSWORD,
                "email": "ob@example.com",
            },
            headers=admin_headers,
        )
        client.put(
            "/api/v1/auth/accounts/only-blocked",
            json={"blocked": True},
            headers=admin_headers,
        )
        resp = client.get(
            "/api/v1/auth/accounts",
            params={"blocked": True},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert items
        assert all(a["blocked"] is True for a in items)
        assert any(a["username"] == "only-blocked" for a in items)
        assert all(a["username"] != "admin" for a in items)

    def test_list_blocked_false_returns_only_unblocked(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "now-blocked",
                "password": _PASSWORD,
                "email": "nb@example.com",
            },
            headers=admin_headers,
        )
        client.put(
            "/api/v1/auth/accounts/now-blocked",
            json={"blocked": True},
            headers=admin_headers,
        )
        resp = client.get(
            "/api/v1/auth/accounts",
            params={"blocked": False},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert items
        assert all(a["blocked"] is False for a in items)
        assert all(a["username"] != "now-blocked" for a in items)
        assert any(a["username"] == "viewer" for a in items)
        assert all(a["username"] != "admin" for a in items)

    def test_list_excludes_core_accounts_by_default(self, recovery_accounts, client, admin_headers):
        from dfe_engine.auth.breakglass import USERNAME as BREAKGLASS

        resp = client.get("/api/v1/auth/accounts", headers=admin_headers)
        assert resp.status_code == 200
        names = {a["username"] for a in resp.json()["items"]}
        assert "admin" not in names
        assert BREAKGLASS not in names
        assert "viewer" in names

    def test_list_include_core_returns_admin_and_breakglass(
        self, recovery_accounts, client, admin_headers
    ):
        from dfe_engine.auth.breakglass import USERNAME as BREAKGLASS

        resp = client.get(
            "/api/v1/auth/accounts",
            params={"include_core": True},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        names = {a["username"] for a in resp.json()["items"]}
        assert "admin" in names
        assert BREAKGLASS in names
        assert "viewer" in names

    def test_list_include_core_false_matches_the_default(self, client, admin_headers):
        omitted = client.get("/api/v1/auth/accounts", headers=admin_headers)
        explicit = client.get(
            "/api/v1/auth/accounts",
            params={"include_core": False},
            headers=admin_headers,
        )
        assert omitted.status_code == 200
        assert explicit.status_code == 200
        assert {a["username"] for a in omitted.json()["items"]} == {
            a["username"] for a in explicit.json()["items"]
        }
        assert "admin" not in {a["username"] for a in omitted.json()["items"]}


class TestGetAccount:
    """GET /api/v1/auth/accounts/{username}"""

    def test_get_account(self, client, admin_headers):
        resp = client.get("/api/v1/auth/accounts/admin", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "admin"
        assert "password_hash" not in data
        assert "email" in data
        assert "phone" in data
        assert "name" in data

    def test_get_nonexistent_returns_404(self, client, admin_headers):
        resp = client.get("/api/v1/auth/accounts/nonexistent", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_get_soft_deleted_returns_404(self, client, admin_headers, app):
        from dfe_engine.auth.accounts import soft_delete_account

        store = app.state.account_store
        store.create("gone-user", "Password1!")
        anonymized = soft_delete_account(store, "gone-user")

        by_old = client.get("/api/v1/auth/accounts/gone-user", headers=admin_headers)
        assert by_old.status_code == 404
        by_new = client.get(f"/api/v1/auth/accounts/{anonymized.username}", headers=admin_headers)
        assert by_new.status_code == 404
        assert by_new.json()["code"] == "not_found"

        listed = client.get("/api/v1/auth/accounts", headers=admin_headers)
        names = {row["username"] for row in listed.json()["items"]}
        assert anonymized.username not in names
        assert "gone-user" not in names


class TestAccountExternalFlag:
    """AccountResponse carries ``external`` so the UI can tell IdP-owned accounts."""

    def test_local_account_surfaces_external_false(self, client, viewer_headers, admin_headers):
        me = client.get("/api/v1/auth/accounts/me", headers=viewer_headers)
        assert me.status_code == 200
        assert me.json()["external"] is False
        got = client.get("/api/v1/auth/accounts/viewer", headers=admin_headers)
        assert got.status_code == 200
        assert got.json()["external"] is False

    def test_oidc_account_surfaces_external_true(self, client, app, admin_headers, api_settings):
        store = app.state.account_store
        store.create("sso-user", "", groups=["dfe-viewers"])
        store.update("sso-user", external=True, source_provider="entra")
        got = client.get("/api/v1/auth/accounts/sso-user", headers=admin_headers)
        assert got.status_code == 200
        assert got.json()["external"] is True
        token = session_token(
            app, api_settings, {"sub": "sso-user", "org_id": "test-org", "groups": ["dfe-viewers"]}
        )
        me = client.get(
            "/api/v1/auth/accounts/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert me.status_code == 200
        assert me.json()["external"] is True

    def test_list_and_create_include_external(self, client, admin_headers):
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "local-user",
                "password": _PASSWORD,
                "email": "local@example.com",
            },
            headers=admin_headers,
        )
        assert created.status_code == 201
        assert created.json()["external"] is False
        listed = client.get("/api/v1/auth/accounts", headers=admin_headers)
        assert listed.status_code == 200
        for account in listed.json()["items"]:
            assert isinstance(account["external"], bool)


class TestUpdateAccount:
    """PUT /api/v1/auth/accounts/{username}"""

    def test_emptying_the_groups_is_refused(self, client, app, admin_headers):
        app.state.account_store.create("kept", _PASSWORD, groups=["dfe-viewers"])
        app.state.group_store.add_member("dfe-viewers", "kept")

        resp = client.put("/api/v1/auth/accounts/kept", json={"groups": []}, headers=admin_headers)

        assert (resp.status_code, [e["field"] for e in resp.json()["errors"]]) == (422, ["groups"])
        assert app.state.account_store.get("kept").groups == ["dfe-viewers"]
        assert "kept" in app.state.group_store.get("dfe-viewers").members

    def test_update_groups(self, client, admin_headers):
        # Create account first
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "updatable",
                "password": _PASSWORD,
                "email": "updatable@example.com",
            },
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/auth/accounts/updatable",
            json={"groups": ["dfe-analysts"]},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["groups"] == ["dfe-analysts"]

        group = client.get("/api/v1/auth/groups/dfe-analysts", headers=admin_headers)
        assert "updatable" in group.json()["members"]

    def test_update_groups_removes_from_old_group(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "grp-sync",
                "password": _PASSWORD,
                "email": "grp-sync@example.com",
                "groups": ["dfe-viewers"],
            },
            headers=admin_headers,
        )
        client.put(
            "/api/v1/auth/accounts/grp-sync",
            json={"groups": ["dfe-analysts"]},
            headers=admin_headers,
        )
        viewers = client.get("/api/v1/auth/groups/dfe-viewers", headers=admin_headers)
        analysts = client.get("/api/v1/auth/groups/dfe-analysts", headers=admin_headers)
        assert "grp-sync" not in viewers.json()["members"]
        assert "grp-sync" in analysts.json()["members"]

    def test_resending_the_groups_repairs_a_membership_the_group_file_lost(
        self, client, app, admin_headers
    ):
        """drift's own list names dfe-analysts. The group file, which decides, does not."""
        app.state.account_store.create("drift", _PASSWORD, groups=["dfe-analysts"])

        resp = client.put(
            "/api/v1/auth/accounts/drift", json={"groups": ["dfe-analysts"]}, headers=admin_headers
        )

        assert resp.status_code == 200, resp.text
        assert "drift" in app.state.group_store.get("dfe-analysts").members
        assert resp.json()["groups"] == ["dfe-analysts"]

    def test_a_new_list_removes_a_membership_its_own_list_lost(self, client, app, admin_headers):
        """drift is listed in dfe-viewers while its own list is empty."""
        app.state.account_store.create("drift", _PASSWORD, groups=[])
        app.state.group_store.add_member("dfe-viewers", "drift")

        resp = client.put(
            "/api/v1/auth/accounts/drift", json={"groups": ["dfe-analysts"]}, headers=admin_headers
        )

        assert resp.status_code == 200, resp.text
        assert "drift" not in app.state.group_store.get("dfe-viewers").members
        assert resp.json()["groups"] == ["dfe-analysts"]


class TestTheGroupsAnAccountShows:
    """An account shows the groups it holds, which the group files decide for a local account."""

    @pytest.fixture
    def drift(self, app) -> None:
        """A local account whose own list names dfe-admins while no group file lists it."""
        app.state.account_store.create("drift", _PASSWORD, groups=["dfe-admins"])

    def test_a_group_named_only_in_its_own_list_is_not_shown(self, client, admin_headers, drift):
        resp = client.get("/api/v1/auth/accounts/drift", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["groups"] == []

    def test_the_list_shows_the_same(self, client, admin_headers, drift):
        resp = client.get(
            "/api/v1/auth/accounts", params={"search": "drift"}, headers=admin_headers
        )

        assert resp.status_code == 200, resp.text
        assert [(a["username"], a["groups"]) for a in resp.json()["items"]] == [("drift", [])]

    def test_scim_shows_the_same(self, client, admin_headers, drift):
        resp = client.get("/api/v1/scim/v2/Users/drift", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert not resp.json().get("groups")

    def test_an_idp_account_shows_the_groups_its_assertion_is_linked_to(
        self, client, app, admin_headers
    ):
        guid = "7b1d0f3e-0000-4000-8000-000000000003"
        app.state.group_store.update("dfe-analysts", source_provider="entra", source_id=guid)
        app.state.account_store.create("jane-corp-com", "", groups=[guid, "dfe-admins"])
        app.state.account_store.update("jane-corp-com", external=True, source_provider="entra")

        resp = client.get("/api/v1/auth/accounts/jane-corp-com", headers=admin_headers)

        # dfe-admins is only a name the IdP sent, so it links nothing.
        assert resp.status_code == 200, resp.text
        assert resp.json()["groups"] == ["dfe-analysts"]
        assert resp.json()["linked_groups"] == [
            {"name": "dfe-analysts", "provider": "entra", "provider_type": ""}
        ]

    def test_a_group_held_only_through_a_sign_in_is_named_with_its_provider(
        self, client, app, admin_headers
    ):
        """A stored membership is not a link, even where a sign-in also links the group."""
        app.state.group_store.update("dfe-analysts", source_provider="okta", source_id="00g-an")
        app.state.group_store.update("dfe-viewers", source_provider="okta", source_id="00g-vw")
        app.state.account_store.create("lin", _PASSWORD)
        app.state.account_store.update(
            "lin",
            identities=[
                LinkedIdentity(
                    groups=["00g-an", "00g-vw"], key="s-1", provider="okta", subject="s-1"
                )
            ],
        )
        for group in ("dfe-infra", "dfe-viewers"):
            app.state.group_store.add_member(group, "lin")

        resp = client.get("/api/v1/auth/accounts/lin", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["groups"] == ["dfe-analysts", "dfe-infra", "dfe-viewers"]
        assert resp.json()["linked_groups"] == [
            {"name": "dfe-analysts", "provider": "okta", "provider_type": ""}
        ]

    def test_update_contact_fields(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "username": "contact-upd",
                "password": _PASSWORD,
                "email": "old@example.com",
                "phone": "+1000",
                "name": "Old Name",
            },
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/auth/accounts/contact-upd",
            json={
                "email": "new@example.com",
                "phone": "+2000",
                "name": "New Name",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["email"] == "new@example.com"
        assert resp.json()["phone"] == "+2000"
        assert resp.json()["name"] == "New Name"

        got = client.get("/api/v1/auth/accounts/contact-upd", headers=admin_headers)
        assert got.json()["email"] == "new@example.com"
        assert got.json()["phone"] == "+2000"
        assert got.json()["name"] == "New Name"

    def test_update_contact_fields_omitted_are_unchanged(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "username": "contact-omit",
                "password": _PASSWORD,
                "email": "keep@example.com",
                "phone": "+1111",
                "name": "Keep Me",
            },
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/auth/accounts/contact-omit",
            json={"enabled": False},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["enabled"] is False
        assert data["email"] == "keep@example.com"
        assert data["phone"] == "+1111"
        assert data["name"] == "Keep Me"

    def test_update_contact_fields_empty_string_clears(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "username": "contact-clear",
                "password": _PASSWORD,
                "email": "gone@example.com",
                "phone": "+9999",
                "name": "Gone",
            },
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/auth/accounts/contact-clear",
            json={"phone": ""},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["email"] == "gone@example.com"
        assert data["phone"] == ""
        assert data["name"] == "Gone"

    def test_a_set_name_cannot_be_cleared(self, app, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Named",
                "password": _PASSWORD,
                "username": "named",
            },
            headers=admin_headers,
        )
        resp = client.put("/api/v1/auth/accounts/named", json={"name": " "}, headers=admin_headers)
        assert (
            resp.status_code,
            resp.json()["code"],
            app.state.account_store.get("named").name,
        ) == (
            422,
            "name_required",
            "Named",
        )

    def test_an_account_with_no_name_still_takes_an_empty_one(self, app, client, admin_headers):
        app.state.account_store.create("unnamed", _PASSWORD)
        resp = client.put(
            "/api/v1/auth/accounts/unnamed",
            json={"name": "", "phone": "+1"},
            headers=admin_headers,
        )
        assert (resp.status_code, resp.json()["phone"]) == (200, "+1")

    @pytest.mark.parametrize(
        ("field", "value"),
        [("email", ""), ("email", _TOO_LONG_EMAIL), ("name", "n" * 257), ("phone", "1" * 65)],
        ids=["email-empty", "email-over", "name-over", "phone-over"],
    )
    def test_update_contact_field_refused(self, client, admin_headers, field, value):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "email-required",
                "password": _PASSWORD,
                "email": "keep@example.com",
            },
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/auth/accounts/email-required",
            json={field: value},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_update_enabled(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "disableme",
                "password": _PASSWORD,
                "email": "disableme@example.com",
            },
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/auth/accounts/disableme",
            json={"enabled": False},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["enabled"] is False
        assert resp.json()["disabled_at"] != ""

        reenabled = client.put(
            "/api/v1/auth/accounts/disableme",
            json={"enabled": True},
            headers=admin_headers,
        )
        assert reenabled.status_code == 200
        assert reenabled.json()["enabled"] is True
        assert reenabled.json()["disabled_at"] == ""

    def test_deactivate_admin_is_allowed_when_another_usable_admin_remains(
        self, recovery_accounts, client, admin_headers
    ):
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "ops",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        resp = client.put(
            "/api/v1/auth/accounts/ops",
            json={"enabled": False},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["enabled"] is False

    def test_strip_admin_group_from_last_usable_admin_is_refused(
        self, recovery_accounts, client, admin_headers, app
    ):
        """When only one usable system admin remains, dropping dfe-admins is refused."""

        store = recovery_accounts.state.account_store
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "ops",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        store.update("admin", enabled=False, allow_protected=True)
        store.update("breakglass", enabled=False, allow_protected=True)
        ops_headers = {
            "Authorization": (
                "Bearer "
                + session_token(
                    app,
                    app.state.settings,
                    {"sub": "ops", "org_id": "test-org", "roles": ["admin"]},
                )
            )
        }

        resp = client.put(
            "/api/v1/auth/accounts/ops",
            json={"groups": ["dfe-viewers"]},
            headers=ops_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "last_admin"
        assert "dfe-admins" in store.get("ops").groups
        assert "ops" in recovery_accounts.state.group_store.get("dfe-admins").members

    def test_strip_admin_group_is_allowed_when_another_usable_admin_remains(
        self, recovery_accounts, client, admin_headers
    ):
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "ops",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        resp = client.put(
            "/api/v1/auth/accounts/ops",
            json={"groups": ["dfe-viewers"]},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["groups"] == ["dfe-viewers"]

    def test_deactivate_own_account_is_refused(self, recovery_accounts, client, admin_headers, app):
        """Even with another admin still usable, an account cannot disable itself."""

        store = recovery_accounts.state.account_store
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "ops",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        ops_headers = {
            "Authorization": (
                "Bearer "
                + session_token(
                    app,
                    app.state.settings,
                    {"sub": "ops", "org_id": "test-org", "roles": ["admin"]},
                )
            )
        }

        resp = client.put(
            "/api/v1/auth/accounts/ops",
            json={"enabled": False},
            headers=ops_headers,
        )

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "self_deactivate"
        assert store.get("ops").enabled is True

    def test_block_own_account_is_refused(self, recovery_accounts, client, admin_headers, app):
        store = recovery_accounts.state.account_store
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "ops",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        ops_headers = {
            "Authorization": (
                "Bearer "
                + session_token(
                    app,
                    app.state.settings,
                    {"sub": "ops", "org_id": "test-org", "roles": ["admin"]},
                )
            )
        }

        resp = client.put(
            "/api/v1/auth/accounts/ops",
            json={"blocked": True},
            headers=ops_headers,
        )

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "self_deactivate"
        assert store.get("ops").blocked is False

    def test_update_blocked(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "blockme",
                "password": _PASSWORD,
                "email": "blockme@example.com",
            },
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/auth/accounts/blockme",
            json={"blocked": True},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["blocked"] is True
        assert resp.json()["blocked_at"] != ""
        got = client.get("/api/v1/auth/accounts/blockme", headers=admin_headers)
        assert got.json()["blocked"] is True
        assert got.json()["blocked_at"] == resp.json()["blocked_at"]

        unblocked = client.put(
            "/api/v1/auth/accounts/blockme",
            json={"blocked": False},
            headers=admin_headers,
        )
        assert unblocked.status_code == 200
        assert unblocked.json()["blocked"] is False
        assert unblocked.json()["blocked_at"] == ""


class TestOwnAccount:
    """GET/PUT /api/v1/auth/accounts/me uses the current session."""

    def test_get_own_account(self, client, viewer_headers):
        resp = client.get("/api/v1/auth/accounts/me", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "viewer"
        assert "password_hash" not in data
        assert "email" in data
        assert "phone" in data
        assert "name" in data

    def test_update_own_contact_fields(self, client, viewer_headers):
        resp = client.put(
            "/api/v1/auth/accounts/me",
            json={
                "email": "viewer@example.com",
                "phone": "+1555",
                "name": "Viewer User",
            },
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["username"] == "viewer"
        assert resp.json()["email"] == "viewer@example.com"
        assert resp.json()["phone"] == "+1555"
        assert resp.json()["name"] == "Viewer User"

        got = client.get("/api/v1/auth/accounts/me", headers=viewer_headers)
        assert got.json()["email"] == "viewer@example.com"
        assert got.json()["phone"] == "+1555"
        assert got.json()["name"] == "Viewer User"

    def test_update_own_omitted_fields_are_unchanged(self, client, viewer_headers):
        client.put(
            "/api/v1/auth/accounts/me",
            json={
                "email": "keep-own@example.com",
                "phone": "+1111",
                "name": "Keep Own",
            },
            headers=viewer_headers,
        )
        resp = client.put(
            "/api/v1/auth/accounts/me",
            json={"name": "Renamed Own"},
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["email"] == "keep-own@example.com"
        assert data["phone"] == "+1111"
        assert data["name"] == "Renamed Own"

    def test_update_own_cannot_change_groups_or_enabled(self, client, app, viewer_headers):
        before = app.state.account_store.get("viewer")
        resp = client.put(
            "/api/v1/auth/accounts/me",
            json={"groups": ["dfe-admins"], "enabled": False},
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        after = app.state.account_store.get("viewer")
        assert after.groups == before.groups
        assert after.enabled is True

    @pytest.mark.parametrize("email", ["", _TOO_LONG_EMAIL], ids=["empty", "too-long"])
    def test_update_own_email_refused(self, client, viewer_headers, email):
        resp = client.put(
            "/api/v1/auth/accounts/me",
            json={"email": email},
            headers=viewer_headers,
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize("field", ["email", "phone", "name"])
    @pytest.mark.parametrize("route", ["PUT /me", "PUT /viewer", "POST "])
    @pytest.mark.parametrize("text", ["a\x85b", "a\ud800b"], ids=ascii)
    def test_text_a_yaml_file_cannot_keep_is_refused(
        self, app, client, admin_headers, viewer_headers, route, field, text
    ):
        method, path = route.split(" ")
        body = {field: text}
        if method == "POST":
            new = {"username": "new", "password": "a-long-password", "groups": ["dfe-viewers"]}
            body = {**new, "name": "New", **body}
        headers = viewer_headers if path == "/me" else admin_headers
        before = app.state.account_store.list()

        resp = client.request(
            method,
            f"/api/v1/auth/accounts{path}",
            content=json.dumps(body),
            headers={**headers, "Content-Type": "application/json"},
        )

        assert resp.status_code == 422, resp.text
        assert field in str(resp.json()["errors"])
        assert app.state.account_store.list() == before


class TestResetOwnPassword:
    """POST /api/v1/auth/accounts/reset-password uses the current session and password."""

    def test_authenticated_user_resets_own_password(self, client, app, viewer_headers):
        resp = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": "test-viewer-pw", "new_password": "viewer-new-pw"},
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        store = app.state.account_store
        assert store.verify_password("viewer", "viewer-new-pw")
        assert not store.verify_password("viewer", "test-viewer-pw")

    def test_a_session_without_the_current_password_cannot_change_it(
        self, client, app, viewer_headers
    ):
        store = app.state.account_store
        before = store.get("viewer").password_hash
        takeover = secrets.token_urlsafe(16)

        missing = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"new_password": takeover},
            headers=viewer_headers,
        )
        wrong = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": "not-the-password", "new_password": takeover},
            headers=viewer_headers,
        )

        assert missing.status_code == 422, missing.text
        assert wrong.status_code == 403, wrong.text
        assert wrong.json()["code"] == "invalid_current_password"
        assert "not-the-password" not in wrong.text
        assert store.get("viewer").password_hash == before

    def test_a_current_password_longer_than_bcrypt_takes_answers_as_a_wrong_one(
        self, client, app, viewer_headers
    ):
        store = app.state.account_store
        before = store.get("viewer").password_hash
        new_password = secrets.token_urlsafe(16)

        wrong = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": "not-the-password", "new_password": new_password},
            headers=viewer_headers,
        )
        long = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": "x" * 73, "new_password": new_password},
            headers=viewer_headers,
        )

        assert (long.status_code, long.json()) == (wrong.status_code, wrong.json())
        assert long.json()["code"] == "invalid_current_password"
        assert store.get("viewer").password_hash == before

    def test_a_new_password_longer_than_bcrypt_takes_is_a_422(self, client, app, viewer_headers):
        store = app.state.account_store
        before = store.get("viewer").password_hash

        resp = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": "test-viewer-pw", "new_password": "x" * 73},
            headers=viewer_headers,
        )

        assert resp.status_code == 422, resp.text
        assert [error["field"] for error in resp.json()["errors"]] == ["new_password"]
        assert store.get("viewer").password_hash == before

    def test_wrong_current_passwords_back_off(self, client, app, viewer_headers):
        store = app.state.account_store
        body = {"current_password": "not-the-password", "new_password": secrets.token_urlsafe(16)}
        statuses = [
            client.post(
                "/api/v1/auth/accounts/reset-password", json=body, headers=viewer_headers
            ).status_code
            for _ in range(5)
        ]

        right = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": "test-viewer-pw", "new_password": secrets.token_urlsafe(16)},
            headers=viewer_headers,
        )

        assert statuses == [403] * 5
        assert right.status_code == 429, right.text
        assert int(right.headers["Retry-After"]) >= 1
        assert store.verify_password("viewer", "test-viewer-pw")

    def test_query_username_cannot_reset_another_account(self, client, app, viewer_headers):
        from tests.unit.test_api.conftest import ADMIN_PASSWORD

        hijack = secrets.token_urlsafe(16)
        resp = client.post(
            "/api/v1/auth/accounts/reset-password",
            params={"username": "admin"},
            json={"current_password": "test-viewer-pw", "new_password": hijack},
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        store = app.state.account_store
        assert store.verify_password("admin", ADMIN_PASSWORD)
        assert store.verify_password("viewer", hijack)

    def test_a_password_under_the_floor_is_refused(self, client, app, viewer_headers):
        store = app.state.account_store
        before = store.get("viewer").password_hash
        short = _short_password()
        resp = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"new_password": short},
            headers=viewer_headers,
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["errors"][0]["field"] == "new_password"
        assert short not in resp.text
        assert store.get("viewer").password_hash == before

    def test_reset_to_current_password_rejected(self, client, viewer_headers):
        resp = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": "test-viewer-pw", "new_password": "test-viewer-pw"},
            headers=viewer_headers,
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "password_reused"
        # No password history is stored, so the message claims no history depth.
        assert "current password" in body["detail"]
        assert re.search(r"last \d+", body["detail"]) is None

    def test_oidc_user_cannot_reset_own_password(self, client, app, api_settings):
        store = app.state.account_store
        store.create("sso-user", "", groups=["dfe-viewers"])
        store.update("sso-user", external=True, source_provider="entra")
        token = session_token(
            app, api_settings, {"sub": "sso-user", "org_id": "test-org", "groups": ["dfe-viewers"]}
        )
        resp = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": "anything-at-all", "new_password": "should-not-apply"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "external_account"
        assert not store.verify_password("sso-user", "should-not-apply")


class TestTheSessionOwnsOnlyItsOwnAccount:
    """GET/PUT /me need no current password, so they and the own-password change bind strictly."""

    def test_an_api_key_owns_no_account(self, client, app):
        store = app.state.account_store
        store.create("apikey-ci", _PASSWORD)
        _, key = app.state.api_key_store.create("ci")
        headers = {"X-API-Key": key}
        new_password = secrets.token_urlsafe(16)

        me = client.get("/api/v1/auth/accounts/me", headers=headers)
        reset = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": _PASSWORD, "new_password": new_password},
            headers=headers,
        )

        assert me.status_code == 404, me.text
        assert reset.status_code == 404, reset.text
        assert store.verify_password("apikey-ci", _PASSWORD)

    def test_a_subject_that_folds_onto_a_local_account_does_not_own_it(
        self, client, app, api_settings
    ):
        store = app.state.account_store
        store.create("bob", _PASSWORD, phone="+61 2 5550 0001")
        token = session_token(app, api_settings, {"sub": "Bob", "org_id": "test-org"})
        headers = {"Authorization": f"Bearer {token}"}
        new_password = secrets.token_urlsafe(16)

        me = client.get("/api/v1/auth/accounts/me", headers=headers)
        put = client.put(
            "/api/v1/auth/accounts/me", json={"phone": "+61 2 5550 9999"}, headers=headers
        )
        reset = client.post(
            "/api/v1/auth/accounts/reset-password",
            json={"current_password": _PASSWORD, "new_password": new_password},
            headers=headers,
        )

        # A subject that binds no account names no session at all.
        assert (me.status_code, put.status_code, reset.status_code) == (401, 401, 401)
        assert store.get("bob").phone == "+61 2 5550 0001"
        assert store.verify_password("bob", _PASSWORD)


class TestResetPassword:
    """POST /api/v1/auth/accounts/{username}/reset-password"""

    def test_admin_cannot_reset_oidc_user_password(self, client, app, admin_headers):
        store = app.state.account_store
        store.create("sso-user", "", groups=["dfe-viewers"])
        store.update("sso-user", external=True, source_provider="entra")
        resp = client.post(
            "/api/v1/auth/accounts/sso-user/reset-password",
            json={"new_password": "should-not-apply"},
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "external_account"
        assert not store.verify_password("sso-user", "should-not-apply")

    def test_a_new_password_longer_than_bcrypt_takes_is_a_422(self, client, app, admin_headers):
        store = app.state.account_store
        before = store.get("viewer").password_hash

        resp = client.post(
            "/api/v1/auth/accounts/viewer/reset-password",
            json={"new_password": "x" * 73},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert [error["field"] for error in resp.json()["errors"]] == ["new_password"]
        assert store.get("viewer").password_hash == before

    def test_reset_password(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "pwreset",
                "password": _PASSWORD,
                "email": "pwreset@example.com",
            },
            headers=admin_headers,
        )
        resp = client.post(
            "/api/v1/auth/accounts/pwreset/reset-password",
            json={"new_password": secrets.token_urlsafe(16)},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["message"] == "password reset"

    def test_reset_to_current_password_rejected(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "pwsame",
                "password": _PASSWORD,
                "email": "pwsame@example.com",
            },
            headers=admin_headers,
        )
        resp = client.post(
            "/api/v1/auth/accounts/pwsame/reset-password",
            json={"new_password": _PASSWORD},
            headers=admin_headers,
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "password_reused"
        # No password history is stored, so the message claims no history depth.
        assert "current password" in body["detail"]
        assert re.search(r"last \d+", body["detail"]) is None

    def test_a_password_under_the_floor_is_refused(self, client, app, admin_headers):
        store = app.state.account_store
        before = store.get("viewer").password_hash
        short = _short_password()
        resp = client.post(
            "/api/v1/auth/accounts/viewer/reset-password",
            json={"new_password": short},
            headers=admin_headers,
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["errors"][0]["field"] == "new_password"
        assert short not in resp.text
        assert store.get("viewer").password_hash == before

    def test_reset_nonexistent_returns_404(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/accounts/ghost/reset-password",
            json={"new_password": _PASSWORD},
            headers=admin_headers,
        )
        assert resp.status_code == 404


class TestRotatePassword:
    """POST /api/v1/auth/accounts/{username}/rotate-password"""

    def test_a_password_kept_outside_dfe_returns_501_with_the_store_command(
        self, client, admin_headers
    ):
        resp = client.post(
            "/api/v1/auth/accounts/admin/rotate-password",
            json={"new_password": "a-newly-minted-admin-password"},
            headers=admin_headers,
        )

        assert resp.status_code == 501
        body = resp.json()
        assert body["code"] == "admin_password_kept_outside_dfe"
        # The wording varies with the detected deploy kind. That it names a store
        # operation rather than an engine one is what matters here.
        assert body["store_command"]

    def test_a_declared_secret_path_writes_the_password_to_the_store(
        self, app, client, admin_headers
    ):
        from dfe_engine.secrets import build_secrets

        settings = app.state.settings
        settings.auth.local.admin_password_secret_path = "auth/admin-password"

        resp = client.post(
            "/api/v1/auth/accounts/admin/rotate-password",
            json={"new_password": "a-newly-minted-admin-password"},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["secret_path"] == "auth/admin-password"
        stored = build_secrets(settings.secrets).get("auth/admin-password")
        assert stored == "a-newly-minted-admin-password"

    def test_a_name_a_deleted_secret_still_holds_answers_409_with_the_remedy(
        self, app, client, admin_headers
    ):
        from tests.support.failing_stores import make_name_held_secrets

        settings = app.state.settings
        settings.auth.local.admin_password_secret_path = "auth/admin-password"
        app.state.dfe_secrets = make_name_held_secrets(root=settings.secrets.path)

        resp = client.post(
            "/api/v1/auth/accounts/admin/rotate-password",
            json={"new_password": "a-newly-minted-admin-password"},
            headers=admin_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict"
        assert "Restore the secret, or wait out its recovery window" in resp.json()["detail"]

    def test_a_regular_account_is_not_store_backed(self, client, admin_headers):
        resp = client.post(
            "/api/v1/auth/accounts/viewer/rotate-password",
            json={"new_password": "a-newly-minted-password"},
            headers=admin_headers,
        )

        assert resp.status_code == 400
        assert resp.json()["code"] == "not_store_backed"

    @pytest.mark.parametrize("password", ["", "short", "changeme"])
    def test_a_password_the_engine_cannot_boot_on_is_refused(self, client, admin_headers, password):
        """Rotating to an empty, short or default password bricks the next start."""
        resp = client.post(
            "/api/v1/auth/accounts/admin/rotate-password",
            json={"new_password": password},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        body = resp.json()
        assert body["errors"][0]["field"] == "new_password"
        assert body["errors"][0]["detail"]

    def test_the_default_password_is_refused_however_it_is_padded(self, client, admin_headers):
        """Long enough to clear the floor, still the password the boot gate refuses."""
        resp = client.post(
            "/api/v1/auth/accounts/admin/rotate-password",
            json={"new_password": "   changeme    "},
            headers=admin_headers,
        )

        assert resp.status_code == 422, resp.text
        assert "default admin password" in resp.json()["errors"][0]["detail"]

    @pytest.mark.parametrize(
        ("password", "status"),
        [("x" * 72, 200), ("x" * 73, 422), ("é" * 37, 422)],
        ids=["72-bytes", "73-bytes", "74-bytes-in-37-chars"],
    )
    def test_a_password_longer_than_bcrypt_takes_never_reaches_the_store(
        self, app, client, admin_headers, password, status
    ):
        """The boot reconcile bcrypt-hashes the rotated value, so a longer one is an unbootable store write."""
        from scalo.secrets.exceptions import SecretNotFoundError

        from dfe_engine.secrets import build_secrets

        settings = app.state.settings
        settings.auth.local.admin_password_secret_path = "auth/admin-password"
        store = build_secrets(settings.secrets)

        def stored() -> str | None:
            try:
                return store.get("auth/admin-password")
            except SecretNotFoundError:
                return None

        before = stored()
        resp = client.post(
            "/api/v1/auth/accounts/admin/rotate-password",
            json={"new_password": password},
            headers=admin_headers,
        )

        assert resp.status_code == status, resp.text
        if status == 200:
            assert stored() == password
            return
        assert [error["field"] for error in resp.json()["errors"]] == ["new_password"]
        assert password not in resp.text
        assert stored() == before


class TestDeleteAccount:
    """DELETE /api/v1/auth/accounts/{username}"""

    def test_delete_account(self, client, admin_headers):
        client.post(
            "/api/v1/auth/accounts",
            json={
                "groups": ["dfe-viewers"],
                "name": "Test User",
                "username": "deleteme",
                "password": _PASSWORD,
                "email": "deleteme@example.com",
            },
            headers=admin_headers,
        )
        resp = client.delete("/api/v1/auth/accounts/deleteme", headers=admin_headers)
        assert resp.status_code == 204

        # Confirm it's gone
        resp = client.get("/api/v1/auth/accounts/deleteme", headers=admin_headers)
        assert resp.status_code == 404

    def test_delete_own_account_is_refused(self, client, admin_headers):
        resp = client.delete("/api/v1/auth/accounts/admin", headers=admin_headers)
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "self_delete"

    def test_delete_admin_is_allowed_when_another_usable_admin_remains(
        self, recovery_accounts, client, admin_headers
    ):
        """Bootstrap admin still signs in, so a second admin-role account may go."""
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "ops",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        resp = client.delete("/api/v1/auth/accounts/ops", headers=admin_headers)
        assert resp.status_code == 204, resp.text

    def test_delete_own_account_as_last_admin_is_self_delete(
        self, recovery_accounts, client, admin_headers, app
    ):
        """The sole usable admin cannot remove itself. self_delete wins over last_admin."""

        store = recovery_accounts.state.account_store
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "ops",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        store.update("admin", enabled=False, allow_protected=True)
        store.update("breakglass", enabled=False, allow_protected=True)
        ops_headers = {
            "Authorization": (
                "Bearer "
                + session_token(
                    app,
                    app.state.settings,
                    {"sub": "ops", "org_id": "test-org", "roles": ["admin"]},
                )
            )
        }

        resp = client.delete("/api/v1/auth/accounts/ops", headers=ops_headers)

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "self_delete"
        assert store.get("ops") is not None


class TestBreakglassDoesNotHoldTheAdminFloor:
    """A usable break-glass account does not let the last real admin be cut off (#347)."""

    @pytest.mark.parametrize(
        ("method", "body"),
        [
            pytest.param("PUT", {"enabled": False}, id="disable"),
            pytest.param("PUT", {"blocked": True}, id="block"),
            pytest.param("PUT", {"groups": ["dfe-viewers"]}, id="demote"),
            pytest.param("DELETE", None, id="delete"),
        ],
    )
    def test_the_last_non_breakglass_admin_is_refused(
        self, recovery_accounts, client, admin_headers, app, method, body
    ):
        store = recovery_accounts.state.account_store
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": "ops",
                "password": _PASSWORD,
                "groups": ["dfe-admins"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, created.text
        store.update("admin", enabled=False, allow_protected=True)
        assert store.get("breakglass").enabled is True
        # A break-glass session reaches no account route, so an admin API key makes the write.
        _meta, key = recovery_accounts.state.api_key_store.create("floor", groups=["dfe-admins"])

        resp = client.request(
            method, "/api/v1/auth/accounts/ops", json=body, headers={"X-API-Key": key}
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "last_admin"
        assert "break-glass" in resp.json()["detail"]
        ops = store.get("ops")
        assert (ops.enabled, ops.blocked) == (True, False)
        assert "ops" in recovery_accounts.state.group_store.get("dfe-admins").members


# -- The protected-name floor (issue #505) --------------------


@pytest.mark.parametrize("username", ["admin", "breakglass"])
class TestProtectedAccounts:
    """The native account router refuses the writes that lock an operator out."""

    def test_put_enabled_false_is_refused(self, recovery_accounts, client, admin_headers, username):
        resp = client.put(
            f"/api/v1/auth/accounts/{username}",
            json={"enabled": False},
            headers=admin_headers,
        )
        assert resp.status_code == 403, resp.text
        # Disabling yourself is refused before the protected-name floor. Another
        # recovery credential still hits protected_account.
        expected = "self_deactivate" if username == "admin" else "protected_account"
        assert resp.json()["code"] == expected
        assert recovery_accounts.state.account_store.get(username).enabled is True

    def test_put_dropping_the_admin_group_is_refused(
        self, recovery_accounts, client, admin_headers, username
    ):
        resp = client.put(
            f"/api/v1/auth/accounts/{username}",
            json={"groups": ["dfe-viewers"]},
            headers=admin_headers,
        )
        assert resp.status_code == 403, resp.text
        account = recovery_accounts.state.account_store.get(username)
        assert account.groups == ["dfe-admins"]
        assert "dfe-viewers" not in recovery_accounts.state.group_store.get("dfe-viewers").members

    def test_delete_is_refused(self, recovery_accounts, client, admin_headers, username):
        resp = client.delete(f"/api/v1/auth/accounts/{username}", headers=admin_headers)
        assert resp.status_code == 403, resp.text
        assert recovery_accounts.state.account_store.get(username) is not None

    def test_rename_leaves_the_original_in_place(
        self, recovery_accounts, client, admin_headers, username
    ):
        """A rename is a create plus a delete, and the delete is what refuses."""
        created = client.post(
            "/api/v1/auth/accounts",
            json={
                "name": "Test User",
                "username": f"{username}-renamed",
                "password": _PASSWORD,
                "groups": ["dfe-viewers"],
            },
            headers=admin_headers,
        )
        assert created.status_code == 201
        resp = client.delete(f"/api/v1/auth/accounts/{username}", headers=admin_headers)
        assert resp.status_code == 403, resp.text
        assert recovery_accounts.state.account_store.get(username) is not None

    def test_password_reset_still_works(self, recovery_accounts, client, admin_headers, username):
        resp = client.post(
            f"/api/v1/auth/accounts/{username}/reset-password",
            json={"new_password": "a-fresh-Pw-99"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert recovery_accounts.state.account_store.verify_password(username, "a-fresh-Pw-99")

    def test_contact_edits_still_work(self, recovery_accounts, client, admin_headers, username):
        resp = client.put(
            f"/api/v1/auth/accounts/{username}",
            json={"email": "ops@example.com", "name": "Recovery"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert recovery_accounts.state.account_store.get(username).email == "ops@example.com"

    def test_adding_a_group_still_works(self, recovery_accounts, client, admin_headers, username):
        resp = client.put(
            f"/api/v1/auth/accounts/{username}",
            json={"groups": ["dfe-admins", "dfe-viewers"]},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert recovery_accounts.state.account_store.get(username).groups == [
            "dfe-admins",
            "dfe-viewers",
        ]
