"""Tests for auth router -- login, me, permissions, 401/403."""

import gc
import secrets
from pathlib import Path

import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from scalo.metrics import create_metrics

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries, create_access_token
from dfe_engine.auth import hyperdx_role
from dfe_engine.auth.accounts import AccountStore
from dfe_engine.auth.groups import GROUPS_SKIPPED
from dfe_engine.auth.local_provider import LocalAuthProvider
from dfe_engine.auth.sessions import SESSION_CLAIM
from dfe_engine.yaml_utils import yaml_dump, yaml_load
from tests.support.accounts import session_token
from tests.support.held_callers import caller_in_group, define_role


def _claims(token: str) -> dict:
    """Read a token the way a peer reads it, signature checked elsewhere."""
    return pyjwt.decode(token, options={"verify_signature": False})


def _new_password(store: AccountStore, username: str) -> None:
    store.reset_password(username, "a-later-password")


def _end_sessions(store: AccountStore, username: str) -> None:
    store.end_sessions(username)


def _disable(store: AccountStore, username: str) -> None:
    store.update(username, enabled=False)


_LATER_CHANGES = [
    pytest.param(_new_password, id="new-password"),
    pytest.param(_end_sessions, id="sessions-ended"),
]


class _ChangesAfterRead(AccountStore):
    """A real store where another writer changes the record just after its *read*-th read.

    The read itself returns the record as it was, so the caller judged the old one.
    """

    def __init__(self, accounts_dir: Path, change, *, read: int) -> None:
        super().__init__(accounts_dir)
        self._change = change
        self._change_on = read
        self._reads = 0
        self.changed = False

    def get(self, username: str):
        account = super().get(username)
        self._reads += 1
        if self._reads == self._change_on:
            self.changed = True
            self._change(self, username)
        return account


class TestLogin:
    """POST /api/v1/auth/login"""

    def test_login_success(self, client: TestClient):
        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "test-admin-pw"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["token_type"] == "bearer"
        assert data["access_token"]
        assert data["user_id"] == "admin"
        assert "admin" in data["roles"]
        assert data["expires_in"] == 30 * 60

    def test_a_sign_in_records_its_time_and_leaves_the_account_unchanged(
        self, app, client: TestClient
    ):
        before = app.state.account_store.get("admin")
        assert before.last_login_at == ""

        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "test-admin-pw"},
        )

        assert resp.status_code == 200, resp.text
        after = app.state.account_store.get("admin")
        assert after.last_login_at != ""
        assert after.updated_at == before.updated_at
        # The token minted before the stamp still answers, and reads the stamp back.
        token = resp.json()["access_token"]
        read = client.get(
            "/api/v1/auth/accounts/admin", headers={"Authorization": f"Bearer {token}"}
        )
        assert read.status_code == 200, read.text
        assert read.json()["last_login_at"] == after.last_login_at

    def test_a_refused_sign_in_records_nothing(self, app, client: TestClient):
        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "not-the-password"},
        )

        assert resp.status_code == 401, resp.text
        assert app.state.account_store.get("admin").last_login_at == ""

    def test_a_local_account_signs_in_with_its_email(self, app, client: TestClient):
        app.state.account_store.create("emailuser", "email-user-pw-1", email="Email.User@corp.com")
        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "email.user@corp.com", "password": "email-user-pw-1"},
        )
        assert (resp.status_code, resp.json()["user_id"]) == (200, "emailuser")

    def test_login_bad_password(self, client: TestClient):
        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "wrong"},
        )
        assert resp.status_code == 401
        data = resp.json()
        assert data["code"] == "unauthorized"

    def test_login_unknown_user(self, client: TestClient):
        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "nobody", "password": "test"},
        )
        assert resp.status_code == 401

    @pytest.mark.parametrize("username", ["admin", "nobody"])
    def test_a_password_longer_than_bcrypt_takes_answers_as_a_wrong_one(
        self, client: TestClient, username: str
    ):
        wrong = client.post("/api/v1/auth/login", json={"username": username, "password": "wrong"})
        long = client.post("/api/v1/auth/login", json={"username": username, "password": "x" * 73})

        assert long.status_code == 401, long.text
        assert long.json() == wrong.json()

    @pytest.mark.parametrize(
        "body",
        [
            {"username": "u" * 255, "password": "wrong"},
            {"username": "admin", "password": "p" * 1025},
        ],
        ids=["username", "password"],
    )
    def test_an_oversized_login_field_is_refused_unhashed(self, client: TestClient, body):
        resp = client.post("/api/v1/auth/login", json=body)

        assert resp.status_code == 422, resp.text
        assert "p" * 1025 not in resp.text

    def test_the_first_72_bytes_never_authenticate_a_longer_password(self, app, client):
        """bcrypt stops at 72 bytes, so a candidate that only starts with the password must fail."""
        password = "p" * 72
        app.state.account_store.create("seventy-two", password)

        exact = client.post(
            "/api/v1/auth/login", json={"username": "seventy-two", "password": password}
        )
        longer = client.post(
            "/api/v1/auth/login", json={"username": "seventy-two", "password": password + "!"}
        )

        assert exact.status_code == 200, exact.text
        assert longer.status_code == 401, longer.text

    def test_login_all_roles(self, client: TestClient):
        """All three local accounts should authenticate."""
        for user, pw in [
            ("admin", "test-admin-pw"),
            ("operator", "test-operator-pw"),
            ("viewer", "test-viewer-pw"),
        ]:
            resp = client.post(
                "/api/v1/auth/login",
                json={"username": user, "password": pw},
            )
            assert resp.status_code == 200, f"Login failed for {user}"
            assert resp.json()["user_id"] == user

    @pytest.mark.parametrize("change", _LATER_CHANGES)
    def test_a_change_after_the_checks_leaves_the_token_refused(
        self, client: TestClient, app, api_settings, change
    ):
        """The token carries the record the password was checked against, not a later one."""
        accounts_dir = Path(api_settings.auth.auth_dir) / "accounts"
        # Login's third read is the one that confirms the record still stands.
        racing = _ChangesAfterRead(accounts_dir, change, read=3)
        app.state.auth_provider = LocalAuthProvider(racing, app.state.group_store)

        login = client.post(
            "/api/v1/auth/login", json={"username": "viewer", "password": "test-viewer-pw"}
        )
        assert login.status_code == 200, login.text
        assert racing.changed
        me = client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"}
        )

        assert me.status_code == 401, me.text
        assert me.json()["code"] == "session_ended"


class TestRefresh:
    """POST /api/v1/auth/refresh"""

    def test_a_token_carrying_no_session_marker_is_not_renewed(
        self, client: TestClient, api_settings
    ):
        """It names no session to carry forward, so its owner signs in again."""
        token = create_access_token(data={"sub": "viewer", "roles": []}, settings=api_settings)
        headers = {"Authorization": f"Bearer {token}"}

        resp = client.post("/api/v1/auth/refresh", headers=headers)

        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == "session_ended"

    # A token request's session check is its 1st account read and refresh's own is its 3rd.
    # A proxy request misses the raw subject on the 1st and binds the stem on the 2nd.
    @pytest.mark.parametrize(
        ("proxied", "change", "after_read", "refused"),
        [
            pytest.param(False, _new_password, 1, True, id="token-new-password-before-refresh"),
            pytest.param(False, _end_sessions, 1, True, id="token-sessions-ended-before-refresh"),
            pytest.param(False, _disable, 1, True, id="token-disabled-before-refresh"),
            pytest.param(False, _new_password, 3, False, id="token-new-password-in-refresh"),
            pytest.param(False, _end_sessions, 3, False, id="token-sessions-ended-in-refresh"),
            pytest.param(True, _end_sessions, 2, False, id="proxy-sessions-ended-before-refresh"),
        ],
    )
    def test_a_change_after_the_session_check_leaves_no_working_token(
        self, client: TestClient, app, api_settings, proxied, change, after_read, refused
    ):
        """Refresh mints with the marker the session was checked with, never a later read's.

        A refresh that sees the session ended answers only that, never the account's state.
        """
        if proxied:
            _link(app, "dfe-analysts")
            headers = {"X-Oidc-Subject": "Alice.Smith@corp", "X-Oidc-Groups": "dfe-analysts"}
            assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
        else:
            login = client.post(
                "/api/v1/auth/login", json={"username": "viewer", "password": "test-viewer-pw"}
            )
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        accounts_dir = Path(api_settings.auth.auth_dir) / "accounts"
        racing = _ChangesAfterRead(accounts_dir, change, read=after_read)
        app.state.account_store = racing

        refreshed = client.post("/api/v1/auth/refresh", headers=headers)

        assert racing.changed
        if refused:
            assert refreshed.status_code == 401, refreshed.text
            assert refreshed.json()["code"] == "session_ended"
        else:
            assert refreshed.status_code == 200, refreshed.text
            me = client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {refreshed.json()['access_token']}"},
            )
            assert me.status_code == 401, me.text
            assert me.json()["code"] == "session_ended"

    def test_refresh_success(self, client: TestClient):
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "test-admin-pw"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        resp = client.post("/api/v1/auth/refresh", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["access_token"]
        assert data["user_id"] == "admin"

    def test_refresh_rejects_disabled_account(self, client: TestClient, admin_headers: dict):
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "viewer", "password": "test-viewer-pw"},
        )
        assert login.status_code == 200
        viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        disable = client.put(
            "/api/v1/auth/accounts/viewer",
            json={"enabled": False},
            headers=admin_headers,
        )
        assert disable.status_code == 200

        # Disabling ends the account's sessions, so the token learns only that.
        resp = client.post("/api/v1/auth/refresh", headers=viewer_headers)
        assert resp.status_code == 401
        assert resp.json()["code"] == "session_ended"


class TestMe:
    """GET /api/v1/auth/me"""

    def test_me_authenticated(self, client: TestClient, admin_headers: dict):
        resp = client.get("/api/v1/auth/me", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == "admin"
        # The token's org_id claim grants nothing: the admin account is bound to no org.
        assert data["org_id"] == ""
        assert "admin" in data["roles"]
        assert "dfe-admins" in data["groups"]
        assert data["external"] is False
        assert data["blocked"] is False
        assert data["disabled_at"] == ""
        assert data["blocked_at"] == ""

    def test_me_oidc_user_surfaces_external_true(self, client: TestClient, app, api_settings):
        store = app.state.account_store
        store.create("sso-user", "", groups=["dfe-viewers"])
        store.update("sso-user", external=True, source_provider="entra")
        token = session_token(
            app, api_settings, {"sub": "sso-user", "org_id": "test-org", "groups": ["dfe-viewers"]}
        )
        resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["external"] is True

    def test_me_invalid_token(self, client: TestClient):
        resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": "Bearer invalid-token-xyz"},
        )
        assert resp.status_code == 401

    def test_me_reflects_group_removal_without_relogin(
        self, client: TestClient, admin_headers: dict, api_settings
    ):
        client.post(
            "/api/v1/auth/groups",
            json={"name": "me-live-group", "roles": ["admin"], "members": ["viewer"]},
            headers=admin_headers,
        )
        token = session_token(
            client.app,
            api_settings,
            {
                "sub": "viewer",
                "org_id": "test-org",
                "roles": ["admin"],
                "groups": ["me-live-group", "dfe-admins"],
            },
        )
        headers = {"Authorization": f"Bearer {token}"}

        before = client.get("/api/v1/auth/me", headers=headers)
        assert "me-live-group" in before.json()["groups"]
        assert "admin" in before.json()["roles"]

        client.delete(
            "/api/v1/auth/groups/me-live-group/members/viewer",
            headers=admin_headers,
        )

        after = client.get("/api/v1/auth/me", headers=headers)
        assert after.status_code == 200
        data = after.json()
        assert "me-live-group" not in data["groups"]
        assert "admin" not in data["roles"]
        assert "data_viewer" in data["roles"]

    @pytest.mark.parametrize(
        ("change", "code", "detail"),
        [
            pytest.param(
                "disable",
                "session_ended",
                "This session has ended; sign in again",
                id="disabled-by-an-admin",
            ),
            pytest.param(
                "block",
                "session_ended",
                "This session has ended; sign in again",
                id="blocked-by-an-admin",
            ),
            pytest.param(
                "logout-then-block",
                "session_ended",
                "This session has ended; sign in again",
                id="blocked-after-logout",
            ),
            pytest.param("block-live", "account_blocked", "Account blocked", id="live-session"),
            pytest.param(
                "block-markerless",
                "session_ended",
                "This session has ended; sign in again",
                id="signed-token-without-a-marker",
            ),
        ],
    )
    def test_only_a_live_session_learns_its_accounts_state(
        self,
        client: TestClient,
        app,
        api_settings,
        admin_headers: dict,
        change: str,
        code: str,
        detail: str,
    ):
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "viewer", "password": "test-viewer-pw"},
        )
        assert login.status_code == 200
        viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        store = app.state.account_store
        if change == "block-markerless":
            # Validly signed, for an account that has never ended a session.
            assert not store.get("viewer").session_epoch
            token = create_access_token(data={"sub": "viewer"}, settings=api_settings)
            viewer_headers = {"Authorization": f"Bearer {token}"}

        if change == "disable":
            client.put(
                "/api/v1/auth/accounts/viewer", json={"enabled": False}, headers=admin_headers
            )
        elif change == "block":
            client.put(
                "/api/v1/auth/accounts/viewer", json={"blocked": True}, headers=admin_headers
            )
        else:
            if change == "logout-then-block":
                assert client.post("/api/v1/auth/logout", headers=viewer_headers).status_code == 204
            # Written verbatim, so the block itself ends no session.
            store.put(store.get("viewer").model_copy(update={"blocked": True}))

        resp = client.get("/api/v1/auth/me", headers=viewer_headers)
        assert resp.status_code == 401
        assert resp.json()["code"] == code
        assert resp.json()["detail"] == detail

    def test_me_rejects_disabled_external_jwt_by_sanitised_name(
        self, client: TestClient, app, api_settings
    ):
        store = app.state.account_store
        store.create("alice-example-com", "", groups=["dfe-viewers"])
        store.update("alice-example-com", external=True, source_provider="entra")
        # Written verbatim, so the disable ends no session and the state is what answers.
        store.put(store.get("alice-example-com").model_copy(update={"enabled": False}))
        token = session_token(
            app,
            api_settings,
            {"sub": "alice@example.com", "org_id": "test-org", "groups": ["dfe-viewers"]},
        )
        resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Account disabled"

    """GET /api/v1/auth/permissions"""

    def test_admin_has_wildcard(self, client: TestClient, admin_headers: dict):
        resp = client.get("/api/v1/auth/permissions", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "*" in data["permissions"]
        assert "admin" in data["roles"]

    def test_viewer_has_limited_perms(self, client: TestClient, viewer_headers: dict):
        resp = client.get("/api/v1/auth/permissions", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "infra_viewer" in data["roles"] or "data_analyst_viewer" in data["roles"]
        assert "source:read" in data["permissions"]
        assert "config:write" not in data["permissions"]

    def test_permissions_ignore_stale_jwt_roles(self, client: TestClient, api_settings):
        """Roles in the JWT are not used. Group membership is authoritative."""

        token = session_token(
            client.app,
            api_settings,
            {
                "sub": "viewer",
                "org_id": "test-org",
                "roles": ["admin"],
                "groups": ["dfe-admins"],
            },
        )
        resp = client.get(
            "/api/v1/auth/permissions",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "admin" not in data["roles"]
        assert "data_viewer" in data["roles"]
        assert "*" not in data["permissions"]

    def test_me_ignores_stale_jwt_when_account_has_no_groups(
        self, admin_headers: dict, api_settings, app, client: TestClient
    ):
        # The API refuses an account with no group, and one is left that way when its last group is deleted.
        app.state.account_store.create(
            "nogrp",
            secrets.token_urlsafe(16),
            email="nogrp@example.com",
            groups=[],
            name="Test User",
        )
        token = session_token(
            client.app,
            api_settings,
            {
                "sub": "nogrp",
                "org_id": "test-org",
                "roles": ["admin"],
                "groups": ["dfe-admins"],
            },
        )
        resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["groups"] == []
        assert data["roles"] == []
        assert "admin" not in data["permissions"]
        assert "*" not in data.get("permissions", [])


class TestTheHyperdxRoleClaim:
    """Every minted token says whether the account may change what a team sees."""

    def test_an_admin_login_carries_a_role_the_fork_allows(self, client: TestClient):
        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "test-admin-pw"},
        )
        assert resp.status_code == 200
        claim = _claims(resp.json()["access_token"])[hyperdx_role.CLAIM]
        assert claim == hyperdx_role.TEAM_ADMIN
        assert claim in hyperdx_role.FORK_ACCEPTS

    def test_a_read_only_login_carries_a_role_the_fork_refuses(self, client: TestClient):
        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "viewer", "password": "test-viewer-pw"},
        )
        assert resp.status_code == 200
        claim = _claims(resp.json()["access_token"])[hyperdx_role.CLAIM]
        assert claim == hyperdx_role.VIEWER
        assert claim not in hyperdx_role.FORK_ACCEPTS

    def test_a_refresh_resolves_the_claim_again_rather_than_copying_it(
        self, client: TestClient, app, api_settings
    ):
        # The viewer's own groups carry no team-admin role, so the refreshed
        # token refuses whatever the presented one claimed.
        marker = app.state.account_store.get("viewer").session_marker()
        headers = _bearer(
            app,
            api_settings,
            "viewer",
            **{hyperdx_role.CLAIM: hyperdx_role.TEAM_ADMIN, SESSION_CLAIM: marker},
        )
        resp = client.post("/api/v1/auth/refresh", headers=headers)
        assert resp.status_code == 200
        assert _claims(resp.json()["access_token"])[hyperdx_role.CLAIM] == hyperdx_role.VIEWER

    def test_an_org_scoped_admin_carries_a_role_the_fork_refuses(self, client: TestClient, app):
        # Its admin role binds at one org's scope, and the fork's admin changes
        # what every team sees.
        password = secrets.token_urlsafe(16)
        app.state.account_store.create("acme-lead", password, groups=["acme-admins"])
        app.state.group_store.create(
            "acme-admins", ["admin"], members=["acme-lead"], scope="org:acme"
        )
        login = client.post(
            "/api/v1/auth/login", json={"username": "acme-lead", "password": password}
        )
        assert login.status_code == 200, login.text
        assert _claims(login.json()["access_token"])[hyperdx_role.CLAIM] == hyperdx_role.MEMBER

        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        refreshed = client.post("/api/v1/auth/refresh", headers=headers)
        assert refreshed.status_code == 200, refreshed.text
        claim = _claims(refreshed.json()["access_token"])[hyperdx_role.CLAIM]
        assert claim == hyperdx_role.MEMBER


class TestTheHyperdxSessionFields:
    """/auth/me answers the fork's two questions live: the dashboard role and the team."""

    def test_an_admin_reads_as_the_platform_reader_with_the_admin_role(
        self, client: TestClient, admin_headers: dict
    ):
        me = client.get("/api/v1/auth/me", headers=admin_headers)

        assert me.status_code == 200, me.text
        assert me.json()["hyperdx_role"] == hyperdx_role.TEAM_ADMIN
        assert me.json()["hyperdx_identity"] == "dfe_query_reader"

    def test_the_identity_is_what_the_connection_read_hands_the_same_session(
        self, client: TestClient, api_settings, viewer_headers: dict
    ):
        from dfe_engine.secrets import build_secrets

        build_secrets(api_settings.secrets).put("ch/service/query_reader", "qr-pw")
        me = client.get("/api/v1/auth/me", headers=viewer_headers)
        conn = client.get("/api/v1/hyperdx/connection", headers=viewer_headers)

        assert me.status_code == 200, me.text
        assert conn.status_code == 200, conn.text
        assert me.json()["hyperdx_identity"] == conn.json()["username"] == "dfe_query_reader"
        assert "password" not in me.json()
        assert "qr-pw" not in me.text

    def test_a_group_change_reaches_the_role_without_a_new_token(
        self, client: TestClient, admin_headers: dict, viewer_headers: dict
    ):
        # The account's groups decide at each request, not the token's claim.
        before = client.get("/api/v1/auth/me", headers=viewer_headers)
        assert before.json()["hyperdx_role"] == hyperdx_role.VIEWER

        client.post(
            "/api/v1/auth/groups",
            json={"name": "hdx-role-live", "roles": ["admin"], "members": ["viewer"]},
            headers=admin_headers,
        )
        promoted = client.get("/api/v1/auth/me", headers=viewer_headers)
        assert promoted.json()["hyperdx_role"] == hyperdx_role.TEAM_ADMIN
        assert promoted.json()["hyperdx_identity"] == "dfe_query_reader"

        client.delete("/api/v1/auth/groups/hdx-role-live/members/viewer", headers=admin_headers)
        demoted = client.get("/api/v1/auth/me", headers=viewer_headers)
        assert demoted.json()["hyperdx_role"] == hyperdx_role.VIEWER

    def test_an_org_scoped_admin_is_a_member_on_its_org_identity(
        self, client: TestClient, app, api_settings
    ):
        app.state.org_registry.create("acme", org_ids=["acme"])
        app.state.account_store.create(
            "acme-lead", secrets.token_urlsafe(16), groups=["acme-leads"]
        )
        app.state.group_store.create(
            "acme-leads", ["org_viewer", "admin"], members=["acme-lead"], scope="org:acme"
        )

        me = client.get("/api/v1/auth/me", headers=_bearer(app, api_settings, "acme-lead"))

        assert me.status_code == 200, me.text
        assert me.json()["hyperdx_role"] == hyperdx_role.MEMBER
        assert me.json()["hyperdx_identity"] == "dfe_org_acme"

    def test_a_session_with_no_groups_has_no_identity(
        self, admin_headers: dict, api_settings, app, client: TestClient
    ):
        # The API refuses an account with no group, and one is left that way when its last group is deleted.
        app.state.account_store.create(
            "hdx-nogrp",
            secrets.token_urlsafe(16),
            email="hdx-nogrp@example.com",
            groups=[],
            name="Test User",
        )

        me = client.get("/api/v1/auth/me", headers=_bearer(client.app, api_settings, "hdx-nogrp"))

        assert me.status_code == 200, me.text
        assert me.json()["hyperdx_identity"] == ""
        assert me.json()["hyperdx_role"] == hyperdx_role.VIEWER


def _bearer(app, api_settings, sub: str, **claims) -> dict[str, str]:
    """Headers for an engine token with *sub* and whatever claims the test names."""
    token = session_token(app, api_settings, {"sub": sub, "org_id": "test-org", **claims})
    return {"Authorization": f"Bearer {token}"}


def _link(app, *names: str) -> None:
    """Link each group, for the gateway's provider, to what an IdP sending names asserts: its name."""
    provider = app.state.settings.auth.proxy_provider
    for name in names:
        app.state.group_store.update(name, source_provider=provider, source_id=name)


class TestRolesFollowTheBoundAccount:
    """A session's store roles are those of the account it binds to, and no other's."""

    @pytest.mark.parametrize("held_by", ["account", "membership"])
    def test_a_token_whose_subject_is_anothers_stem_gets_none_of_their_roles(
        self, client: TestClient, app, api_settings, held_by
    ):
        """alice-smith-corp records Alice.Smith@corp, so a token for the bare stem binds nothing."""
        _link(app, "dfe-admins")
        signed_in = client.get(
            "/api/v1/auth/me",
            headers={"X-Oidc-Subject": "Alice.Smith@corp", "X-Oidc-Groups": "dfe-admins"},
        )
        assert signed_in.status_code == 200, signed_in.text
        if held_by == "membership":
            app.state.account_store.update("alice-smith-corp", groups=[])
            app.state.group_store.add_member("dfe-admins", "alice-smith-corp")

        resp = client.get("/api/v1/auth/me", headers=_bearer(app, api_settings, "alice-smith-corp"))

        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == "session_ended"

    def test_a_token_whose_subject_is_anothers_stem_sees_none_of_their_groups(
        self, client: TestClient, app, api_settings
    ):
        """Members see their own groups, and the bare stem is not a member of Alice's."""
        _link(app, "dfe-analysts")
        client.get(
            "/api/v1/auth/me",
            headers={"X-Oidc-Subject": "Alice.Smith@corp", "X-Oidc-Groups": "dfe-analysts"},
        )
        app.state.group_store.add_member("dfe-analysts", "alice-smith-corp")

        resp = client.get(
            "/api/v1/auth/groups", headers=_bearer(app, api_settings, "alice-smith-corp")
        )

        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == "session_ended"

    def test_a_proxied_user_with_no_local_account_gets_its_claim_groups(
        self, client: TestClient, app
    ):
        _link(app, "dfe-analysts")
        resp = client.get(
            "/api/v1/auth/me",
            headers={"X-Oidc-Subject": "nia@example.com", "X-Oidc-Groups": "dfe-analysts"},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["roles"] == ["data_analyst"]

    def test_a_token_with_no_account_behind_it_gets_no_roles_from_its_claim(
        self, client: TestClient, app, api_settings
    ):
        """Every real login binds an account, so a token for none names no session."""
        headers = _bearer(app, api_settings, "omar@example.com", groups=["dfe-analysts"])

        resp = client.get("/api/v1/auth/me", headers=headers)

        assert app.state.account_store.get("omar-example-com") is None
        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == "session_ended"

    def test_a_deleted_accounts_live_token_is_refused(self, client: TestClient, app):
        password = secrets.token_urlsafe(16)
        app.state.account_store.create("leaver", password, groups=["dfe-admins"])
        app.state.group_store.add_member("dfe-admins", "leaver")
        login = client.post("/api/v1/auth/login", json={"username": "leaver", "password": password})
        assert "admin" in login.json()["roles"]
        app.state.group_store.remove_member("dfe-admins", "leaver")
        app.state.account_store.delete("leaver")

        resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        )

        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == "session_ended"

    def test_a_bound_idp_user_gets_its_accounts_roles(self, client: TestClient, app, api_settings):
        """Alice.Smith@corp binds alice-smith-corp through the stem. The claim is not consulted."""
        _link(app, "dfe-analysts")
        client.get(
            "/api/v1/auth/me",
            headers={"X-Oidc-Subject": "Alice.Smith@corp", "X-Oidc-Groups": "dfe-analysts"},
        )

        resp = client.get(
            "/api/v1/auth/me",
            headers=_bearer(app, api_settings, "Alice.Smith@corp", groups=["dfe-admins"]),
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["roles"] == ["data_analyst"]

    def test_a_scim_adopted_local_login_whose_subject_differs_is_unbound(
        self, client: TestClient, app
    ):
        """Login answers, but no account backs the session, so it carries no role and its token is refused."""
        password = secrets.token_urlsafe(16)
        store = app.state.account_store
        store.create("bob", password, groups=["dfe-analysts"])
        store.update("bob", source_provider="scim", subject="bob@corp")
        app.state.group_store.add_member("dfe-analysts", "bob")

        login = client.post("/api/v1/auth/login", json={"username": "bob", "password": password})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        me = client.get("/api/v1/auth/me", headers=headers)
        refreshed = client.post("/api/v1/auth/refresh", headers=headers)

        assert login.status_code == 200, login.text
        assert login.json()["roles"] == []
        assert me.status_code == 401, me.text
        assert me.json()["code"] == "session_ended"
        assert refreshed.status_code == 401, refreshed.text

    def test_a_local_login_gets_its_accounts_roles(self, client: TestClient):
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "operator", "password": "test-operator-pw"},
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        resp = client.get("/api/v1/auth/me", headers=headers)

        assert resp.status_code == 200, resp.text
        assert sorted(resp.json()["roles"]) == ["data_analyst", "infra_admin"]

    def test_a_scim_account_bound_by_stem_gets_its_roles(
        self, client: TestClient, app, api_settings
    ):
        """jane.doe stems onto the SCIM record jane-doe, which records her as its subject."""
        store = app.state.account_store
        store.create("jane-doe", secrets.token_urlsafe(16), groups=["dfe-analysts"])
        store.update("jane-doe", source_provider="scim", subject="jane.doe")
        # SCIM lists its members in the group, which is what a SCIM group grants by.
        app.state.group_store.add_member("dfe-analysts", "jane-doe")

        resp = client.get("/api/v1/auth/me", headers=_bearer(app, api_settings, "jane.doe"))

        assert resp.status_code == 200, resp.text
        assert resp.json()["roles"] == ["data_analyst"]

    def test_an_api_key_keeps_its_own_groups(self, client: TestClient, app):
        _, key = app.state.api_key_store.create("ci-analyst", groups=["dfe-analysts"])

        resp = client.get("/api/v1/auth/me", headers={"X-API-Key": key})

        assert resp.status_code == 200, resp.text
        assert resp.json()["roles"] == ["data_analyst"]

    def test_a_token_minted_for_an_api_key_gets_no_roles(
        self, client: TestClient, app, api_settings
    ):
        """An API-key subject binds no account, so a token for one names no session."""
        app.state.api_key_store.create("ci-analyst", groups=["dfe-analysts"])
        headers = _bearer(app, api_settings, "apikey:ci-analyst", groups=["dfe-analysts"])

        resp = client.get("/api/v1/auth/me", headers=headers)

        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == "session_ended"

    @pytest.mark.parametrize("state", ["live", "revoked", "disabled", "expired"])
    def test_a_token_minted_for_an_api_key_holds_nothing_whatever_the_key(
        self, client: TestClient, app, api_settings, state
    ):
        """The key's own state never reaches the token: it binds no account, live or not."""
        store = app.state.api_key_store
        meta, _ = store.create("ci-admin", groups=["dfe-admins"])
        key_file = store._keys_dir / "ci-admin.yaml"
        if state == "revoked":
            store.revoke(meta.short_token)
        elif state == "disabled":
            yaml_dump({**yaml_load(key_file), "enabled": False}, key_file)
        elif state == "expired":
            yaml_dump({**yaml_load(key_file), "expires_at": "2020-01-01T00:00:00+00:00"}, key_file)
        headers = _bearer(
            app,
            api_settings,
            "apikey:ci-admin",
            roles=["admin"],
            groups=["dfe-admins"],
            org_ids=["acme"],
        )

        me = client.get("/api/v1/auth/me", headers=headers)
        keys = client.get("/api/v1/auth/api-keys", headers=headers)

        assert (me.status_code, keys.status_code) == (401, 401), me.text
        assert me.json()["code"] == keys.json()["code"] == "session_ended"

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(
                "roles: [admin]\nmembers: [viewer]\nscope: org:../elsewhere/outside\n",
                id="bad-scope",
            ),
            pytest.param("roles: [admin\nmembers: [viewer]\n", id="malformed-yaml"),
            pytest.param("- admin\n- viewer\n", id="not-a-mapping"),
        ],
    )
    def test_an_unloadable_group_file_leaves_other_sessions_their_roles(
        self, client: TestClient, app, viewer_headers: dict, content
    ):
        """Every session lists the groups, so one unloadable file must not fail them all."""
        (app.state.group_store._dir / "climber.yaml").write_text(content, encoding="utf-8")

        resp = client.get("/api/v1/auth/me", headers=viewer_headers)

        assert resp.status_code == 200, resp.text
        assert "admin" not in resp.json()["roles"]
        assert "data_viewer" in resp.json()["roles"]

    def test_a_group_file_nested_past_the_parser_limit_leaves_sessions_and_logins_working(
        self, client: TestClient, app, viewer_headers: dict
    ):
        """The parser recurses per nesting level, so ~3000 levels raise RecursionError."""
        depth = 3000
        (app.state.group_store._dir / "climber.yaml").write_text(
            "roles: " + "[" * depth + "]" * depth + "\n", encoding="utf-8"
        )

        # A finalizer run at the bottom of that parse has no stack left, and pytest fails the test for it.
        gc.collect()
        gc.disable()
        try:
            first = client.get("/api/v1/auth/me", headers=viewer_headers)
            second = client.get("/api/v1/auth/me", headers=viewer_headers)
            login = client.post(
                "/api/v1/auth/login",
                json={"username": "operator", "password": "test-operator-pw"},
            )
        finally:
            gc.enable()

        assert first.status_code == 200, first.text
        assert "data_viewer" in first.json()["roles"]
        assert second.status_code == 200, second.text
        assert login.status_code == 200, login.text
        assert sorted(login.json()["roles"]) == ["data_analyst", "infra_admin"]

    def test_creating_a_group_over_an_unloadable_file_is_a_conflict(
        self, client: TestClient, app, admin_headers: dict
    ):
        """The name is taken by a file that does not load, so the create must not replace it."""
        stored = app.state.group_store._dir / "climber.yaml"
        stored.write_text("roles: [admin]\nscope: org:../elsewhere/outside\n", encoding="utf-8")

        resp = client.post(
            "/api/v1/auth/groups", json={"name": "climber", "roles": []}, headers=admin_headers
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict"
        assert "org:../elsewhere/outside" in stored.read_text(encoding="utf-8")

    def test_an_idp_user_added_to_a_group_by_hand_keeps_its_idp_groups(
        self, client: TestClient, app, admin_headers: dict, api_settings
    ):
        """jane's IdP asserts dfe-admins. An operator adding her to dfe-viewers adds, not replaces."""
        _link(app, "dfe-admins")
        signed_in = client.get(
            "/api/v1/auth/me",
            headers={"X-Oidc-Subject": "jane@example.com", "X-Oidc-Groups": "dfe-admins"},
        )
        assert signed_in.status_code == 200, signed_in.text
        added = client.post(
            "/api/v1/auth/groups/dfe-viewers/members",
            json={"username": "jane-example-com"},
            headers=admin_headers,
        )
        assert added.status_code == 200, added.text

        resp = client.get("/api/v1/auth/me", headers=_bearer(app, api_settings, "jane@example.com"))

        assert resp.status_code == 200, resp.text
        assert "admin" in resp.json()["roles"]
        assert "data_viewer" in resp.json()["roles"]
        assert sorted(resp.json()["groups"]) == ["dfe-admins", "dfe-viewers"]


class TestATokenWhoseSubjectNamesAnAccountItDoesNotBind:
    """alice-smith-corp records Alice.Smith@corp, so a token for the bare name is not hers."""

    @pytest.fixture
    def laundered(self, client: TestClient, app, api_settings) -> dict[str, str]:
        """A token for the bare name whose claim carries Alice's groups, as a refresh once wrote."""
        _link(app, "dfe-admins")
        signed_in = client.get(
            "/api/v1/auth/me",
            headers={"X-Oidc-Subject": "Alice.Smith@corp", "X-Oidc-Groups": "dfe-admins"},
        )
        assert signed_in.status_code == 200, signed_in.text
        return _bearer(app, api_settings, "alice-smith-corp", groups=["dfe-admins"])

    def test_its_claim_groups_give_it_no_session(self, client: TestClient, laundered):
        resp = client.get("/api/v1/auth/me", headers=laundered)

        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == "session_ended"

    def test_it_cannot_refresh(self, client: TestClient, laundered):
        """Each refresh issues a new expiry, so a refreshable token here never expires."""
        resp = client.post("/api/v1/auth/refresh", headers=laundered)

        assert resp.status_code == 401, resp.text


def _listed(client: TestClient, headers: dict[str, str]) -> list[str]:
    resp = client.get("/api/v1/auth/groups", headers=headers)
    assert resp.status_code == 200, resp.text
    return [g["name"] for g in resp.json()["items"]]


class TestAMemberSeesTheGroupsItHolds:
    """No group:read, so only the groups the session's own roles come from are listed."""

    def test_a_proxied_idp_user_sees_its_idp_group(self, client: TestClient, app):
        _link(app, "dfe-analysts")
        headers = {"X-Oidc-Subject": "nia@example.com", "X-Oidc-Groups": "dfe-analysts"}

        assert _listed(client, headers) == ["dfe-analysts"]

    def test_a_bound_idp_token_sees_its_idp_group(self, client: TestClient, app, api_settings):
        _link(app, "dfe-analysts")
        client.get(
            "/api/v1/auth/me",
            headers={"X-Oidc-Subject": "nia@example.com", "X-Oidc-Groups": "dfe-analysts"},
        )

        assert _listed(client, _bearer(app, api_settings, "nia@example.com")) == ["dfe-analysts"]

    def test_a_group_the_idp_names_by_its_provider_id_is_listed(self, client: TestClient, app):
        """Entra asserts object GUIDs, which the sync records as the group's source_id."""
        guid = "7b1d0f3e-0000-4000-8000-000000000001"
        app.state.group_store.create("entra-analysts", ["data_analyst"])
        app.state.group_store.update("entra-analysts", source_provider="oidc", source_id=guid)
        headers = {"X-Oidc-Subject": "nia@example.com", "X-Oidc-Groups": guid}

        assert _listed(client, headers) == ["entra-analysts"]

    def test_an_api_key_sees_its_own_group(self, client: TestClient, app):
        _, key = app.state.api_key_store.create("ci-analyst", groups=["dfe-analysts"])

        assert _listed(client, {"X-API-Key": key}) == ["dfe-analysts"]

    def test_a_group_it_does_not_hold_stays_hidden(self, client: TestClient, app):
        _link(app, "dfe-analysts")
        headers = {"X-Oidc-Subject": "nia@example.com", "X-Oidc-Groups": "dfe-analysts"}

        resp = client.get("/api/v1/auth/groups/dfe-admins", headers=headers)

        assert resp.status_code == 404, resp.text

    def test_an_api_keys_group_named_as_anothers_provider_id_stays_hidden(
        self, client: TestClient, app
    ):
        """An API key's groups are names an operator chose, so the name decides first."""
        app.state.group_store.create("shadow-analysts", ["admin"])
        app.state.group_store.update(
            "shadow-analysts", source_provider="oidc", source_id="dfe-analysts"
        )
        _, key = app.state.api_key_store.create("ci-analyst", groups=["dfe-analysts"])
        headers = {"X-API-Key": key}

        listed = _listed(client, headers)
        fetched = client.get("/api/v1/auth/groups/shadow-analysts", headers=headers)
        me = client.get("/api/v1/auth/me", headers=headers)

        assert listed == ["dfe-analysts"]
        assert fetched.status_code == 404, fetched.text
        assert me.json()["roles"] == ["data_analyst"]

    def test_an_idp_assertion_takes_the_group_linked_to_it_not_the_one_of_its_name(
        self, client: TestClient, app
    ):
        """A group of the asserted name is not the IdP's. The group linked to that id is."""
        app.state.group_store.create("linked-analysts", ["data_viewer"])
        app.state.group_store.update(
            "linked-analysts", source_provider="oidc", source_id="dfe-analysts"
        )
        headers = {"X-Oidc-Subject": "nia@example.com", "X-Oidc-Groups": "dfe-analysts"}

        listed = _listed(client, headers)
        fetched = client.get("/api/v1/auth/groups/dfe-analysts", headers=headers)
        me = client.get("/api/v1/auth/me", headers=headers)

        assert listed == ["linked-analysts"]
        assert fetched.status_code == 404, fetched.text
        assert me.json()["roles"] == ["data_viewer"]


class TestOnlyASessionBoundToAnAccountRefreshes:
    """A refresh issues a new expiry, so what it refreshes must still be an account."""

    @pytest.mark.parametrize("revoked", [False, True], ids=["live-key", "revoked-key"])
    def test_a_token_minted_for_an_api_key_cannot_refresh(
        self, client: TestClient, app, api_settings, revoked
    ):
        meta, _ = app.state.api_key_store.create("ci-admin", groups=["dfe-admins"])
        if revoked:
            app.state.api_key_store.revoke(meta.short_token)
        headers = _bearer(app, api_settings, "apikey:ci-admin", groups=["dfe-admins"])

        resp = client.post("/api/v1/auth/refresh", headers=headers)

        assert resp.status_code == 401, resp.text

    def test_an_api_key_cannot_mint_a_token_by_refreshing(self, client: TestClient, app):
        _, key = app.state.api_key_store.create("ci-admin", groups=["dfe-admins"])

        resp = client.post("/api/v1/auth/refresh", headers={"X-API-Key": key})

        assert resp.status_code == 401, resp.text

    def test_a_deleted_accounts_token_cannot_refresh(self, client: TestClient, app):
        password = secrets.token_urlsafe(16)
        app.state.account_store.create("leaver", password, groups=["dfe-analysts"])
        login = client.post("/api/v1/auth/login", json={"username": "leaver", "password": password})
        assert login.status_code == 200, login.text
        app.state.account_store.delete("leaver")

        resp = client.post(
            "/api/v1/auth/refresh",
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        )

        assert resp.status_code == 401, resp.text

    def test_a_local_login_still_refreshes(self, client: TestClient):
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "operator", "password": "test-operator-pw"},
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        resp = client.post("/api/v1/auth/refresh", headers=headers)

        assert resp.status_code == 200, resp.text
        assert sorted(resp.json()["roles"]) == ["data_analyst", "infra_admin"]

    def test_a_proxy_session_refresh_mints_a_token_that_works_as_a_bearer(
        self, client: TestClient, app
    ):
        """The proxy asserted the identity on the request, so the account as it stands is the session."""
        _link(app, "dfe-analysts")
        proxy = {"X-Oidc-Subject": "Alice.Smith@corp", "X-Oidc-Groups": "dfe-analysts"}
        assert client.get("/api/v1/auth/me", headers=proxy).status_code == 200

        refreshed = client.post("/api/v1/auth/refresh", headers=proxy)
        assert refreshed.status_code == 200, refreshed.text
        me = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {refreshed.json()['access_token']}"},
        )

        assert me.status_code == 200, me.text
        assert me.json()["user_id"] == "Alice.Smith@corp"

    def test_a_bound_idp_user_still_refreshes(self, client: TestClient, app, api_settings):
        """Alice.Smith@corp binds alice-smith-corp through the stem, which records her."""
        _link(app, "dfe-analysts")
        client.get(
            "/api/v1/auth/me",
            headers={"X-Oidc-Subject": "Alice.Smith@corp", "X-Oidc-Groups": "dfe-analysts"},
        )

        marker = app.state.account_store.get("alice-smith-corp").session_marker()
        resp = client.post(
            "/api/v1/auth/refresh",
            headers=_bearer(
                app,
                api_settings,
                "Alice.Smith@corp",
                groups=["dfe-analysts"],
                **{SESSION_CLAIM: marker},
            ),
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["roles"] == ["data_analyst"]

    def test_with_auth_disabled_a_refresh_is_not_refused(self, api_settings):
        """The dev posture's anonymous session has no account, and still refreshes."""
        settings = api_settings.model_copy(
            update={"env": "dev", "auth": api_settings.auth.model_copy(update={"enabled": False})}
        )
        app = create_app(settings=settings)
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                resp = client.post("/api/v1/auth/refresh")
        finally:
            _registries.clear()

        assert resp.status_code == 200, resp.text
        assert resp.json()["user_id"] == "dev"


class TestTheHyperdxRoleReadsWhatAuthorizeReads:
    """``/auth/me`` decides the fork's role on the grants and role definitions authz uses."""

    def test_with_auth_disabled_the_dev_root_is_a_hyperdx_admin(self, api_settings):
        """The dev posture's anonymous session holds admin as a bare role, with no grants."""
        settings = api_settings.model_copy(
            update={"env": "dev", "auth": api_settings.auth.model_copy(update={"enabled": False})}
        )
        app = create_app(settings=settings)
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                me = client.get("/api/v1/auth/me")
        finally:
            _registries.clear()

        assert me.status_code == 200, me.text
        assert me.json()["hyperdx_role"] == "admin"

    def test_a_role_in_the_live_definitions_decides_the_claim(self, app, client, api_settings):
        define_role(app, "live_author", ["query:write"], scoped=False)
        author = caller_in_group(
            app, api_settings, "live-author", roles=["live_author"], org_ids=[]
        )

        assert author.get("/api/v1/auth/me").json()["hyperdx_role"] == "member"


class TestAMembershipTakenAwayIsGoneFromTheNextRequest:
    """An org's ClickHouse credential is handed out on org_ids, so a removed member loses it."""

    @pytest.fixture
    def orla(self, client: TestClient, app) -> dict[str, str]:
        """A local account in one org's group, and a token its refresh minted with that org."""
        password = secrets.token_urlsafe(16)
        app.state.account_store.create("orla", password, groups=["acme-analysts"])
        app.state.group_store.create(
            "acme-analysts", ["data_analyst"], members=["orla"], scope="org:acme"
        )
        login = client.post("/api/v1/auth/login", json={"username": "orla", "password": password})
        assert login.status_code == 200, login.text
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        refreshed = client.post("/api/v1/auth/refresh", headers=headers)
        assert refreshed.status_code == 200, refreshed.text
        assert _claims(refreshed.json()["access_token"])["org_ids"] == ["acme"]
        return {"Authorization": f"Bearer {refreshed.json()['access_token']}"}

    def test_a_refresh_after_removal_mints_no_org(
        self, client: TestClient, admin_headers: dict, orla
    ):
        removed = client.delete(
            "/api/v1/auth/groups/acme-analysts/members/orla", headers=admin_headers
        )
        assert removed.status_code == 200, removed.text

        refreshed = client.post("/api/v1/auth/refresh", headers=orla)
        assert refreshed.status_code == 200, refreshed.text
        fresh = {"Authorization": f"Bearer {refreshed.json()['access_token']}"}

        assert _claims(refreshed.json()["access_token"])["org_ids"] == []
        assert refreshed.json()["roles"] == []
        assert client.get("/api/v1/auth/me", headers=fresh).json()["org_ids"] == []
        assert client.get("/api/v1/auth/me", headers=orla).json()["org_ids"] == []

    def test_a_hand_edit_of_the_group_file_takes_the_org_away(self, client: TestClient, app, orla):
        """The account record still names the group. The group file decides."""
        group_file = app.state.group_store._dir / "acme-analysts.yaml"
        yaml_dump({**yaml_load(group_file), "members": []}, group_file)

        me = client.get("/api/v1/auth/me", headers=orla)
        refreshed = client.post("/api/v1/auth/refresh", headers=orla)

        assert app.state.account_store.get("orla").groups == ["acme-analysts"]
        assert me.status_code == 200, me.text
        assert (me.json()["roles"], me.json()["groups"], me.json()["org_ids"]) == ([], [], [])
        assert refreshed.status_code == 200, refreshed.text
        assert _claims(refreshed.json()["access_token"])["org_ids"] == []


def _sample(exposition: str, name: str, labels: dict[str, str]) -> float | None:
    for family in text_string_to_metric_families(exposition):
        for sample in family.samples:
            if sample.name == name and sample.labels == labels:
                return sample.value
    return None


def test_an_unloadable_group_file_is_counted_on_the_engines_metrics(api_settings):
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    app = create_app(settings=api_settings, metrics_manager=manager)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            app.state.account_store.create(
                "counted", secrets.token_urlsafe(16), groups=["dfe-analysts"]
            )
            app.state.group_store.add_member("dfe-analysts", "counted")
            (app.state.group_store._dir / "climber.yaml").write_text(
                "roles: [admin\n", encoding="utf-8"
            )
            headers = _bearer(app, api_settings, "counted")
            first = client.get("/api/v1/auth/me", headers=headers)
            client.get("/api/v1/auth/me", headers=headers)
    finally:
        _registries.clear()

    assert first.status_code == 200, first.text
    assert first.json()["roles"] == ["data_analyst"]
    assert _sample(manager.metrics_text, GROUPS_SKIPPED, {"reason": "unreadable"}) == 1
