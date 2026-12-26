#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_org_delete_cascade.py
#  Purpose:      Deleting an org deletes its accounts, API keys and sign-in providers, and nothing of another org's
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.api.v1 import orgs as orgs_routes
from dfe_engine.auth.api_keys import APIKeyStore
from dfe_engine.auth.oidc.models import OIDCProvider
from tests.support.present import present

ORGS = "/api/v1/orgs"
PASSWORD = "Correct-Horse-Battery-9"


def _bound(*, app: FastAPI, org: str) -> dict[str, list[str]]:
    """The accounts, API keys and sign-in providers bound to *org*."""
    return {
        "accounts": sorted(
            account.username for account in app.state.account_store.list() if account.org == org
        ),
        "keys": sorted(key.name for key in app.state.api_key_store.list() if key.org == org),
        "providers": sorted(
            name
            for name, provider in app.state.oidc_provider_registry.list()
            if provider.org == org
        ),
    }


def _seed(*, admin_headers: dict[str, str], app: FastAPI, client: TestClient, org: str) -> None:
    """Create *org* with one account, one API key and one sign-in provider of its own."""
    resp = client.post(ORGS, headers=admin_headers, json={"name": org})
    assert resp.status_code == 201, resp.text
    app.state.account_store.create(f"{org}-user", PASSWORD, groups=[f"{org}-viewers"], org=org)
    app.state.api_key_store.create(f"{org}-key", groups=[f"{org}-viewers"], org=org)
    app.state.oidc_provider_registry.create(
        f"{org}-idp",
        OIDCProvider(issuer=f"https://{org}.example", org=org, type="generic"),
    )


@pytest.fixture
def two_orgs(admin_headers: dict[str, str], app: FastAPI, client: TestClient) -> None:
    """globex and initech, each with an account, an API key and a sign-in provider."""
    for org in ("globex", "initech"):
        _seed(admin_headers=admin_headers, app=app, client=client, org=org)


class TestOrgDelete:
    def test_takes_its_groups_off_every_key(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        two_orgs: None,
        audit_events: list[dict],
    ):
        store = app.state.api_key_store
        _, only = store.create("only", groups=["globex-admins"])
        store.create("both", groups=["dfe-viewers", "globex-viewers"])
        store.create("bare")

        assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204
        assert client.post(ORGS, headers=admin_headers, json={"name": "globex"}).status_code == 201

        assert {key.name: key.groups for key in store.list()} == {
            "bare": [],
            "both": ["dfe-viewers"],
            "initech-key": ["initech-viewers"],
        }
        read = client.get("/api/v1/auth/accounts", headers={"X-API-Key": only})
        assert read.status_code == 401
        (updated,) = [e for e in audit_events if e["event"] == "auth.api_key.updated"]
        assert updated["details"] == {"groups": ["dfe-viewers"], "removed": ["globex-viewers"]}

    def test_a_new_org_takes_no_key_left_from_an_earlier_one(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, two_orgs: None
    ):
        store = app.state.api_key_store
        assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204
        # Keys written after the delete swept them, as one minted during it is.
        store.create("late", groups=["globex-admins"])
        store.create("both", groups=["dfe-viewers", "globex-viewers"])
        store.create("bound", org="globex")

        assert client.post(ORGS, headers=admin_headers, json={"name": "globex"}).status_code == 201

        assert {key.name: key.groups for key in store.list()} == {
            "both": ["dfe-viewers"],
            "initech-key": ["initech-viewers"],
        }

    def test_a_key_revoked_while_its_groups_are_taken_off_stays_revoked(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        two_orgs: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        store = app.state.api_key_store
        key, _ = store.create("both", groups=["dfe-viewers", "globex-viewers"])
        real = APIKeyStore._write
        revoker = threading.Thread(target=store.revoke, args=(key.short_token,))

        def write(self, meta):
            if meta.name == "both" and revoker.ident is None:
                revoker.start()
                # A revoke that has to wait is still waiting when this gives up.
                revoker.join(1)
            return real(self, meta)

        monkeypatch.setattr(APIKeyStore, "_write", write)
        assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204
        revoker.join(5)

        assert (revoker.ident is not None, store.get("both")) == (True, None)

    def test_keeps_a_key_naming_a_group_whose_file_does_not_load(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        two_orgs: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        groups = app.state.group_store
        groups.delete("globex-viewers")
        groups.create("globex-viewers", ["data_viewer"])
        app.state.api_key_store.create("system", groups=["globex-viewers"])
        real = orgs_routes.delete_org_accounts

        def damage(**kwargs):
            # After the delete has checked the file, so only the key sweep meets it.
            groups._path("globex-viewers").write_text("members: [", encoding="utf-8")
            return real(**kwargs)

        monkeypatch.setattr(orgs_routes, "delete_org_accounts", damage)
        client.delete(f"{ORGS}/globex", headers=admin_headers)

        kept = app.state.api_key_store.get("system")
        assert kept is not None
        assert kept.groups == ["globex-viewers"]

    def test_takes_what_is_bound_to_it(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, two_orgs: None
    ):
        resp = client.delete(f"{ORGS}/globex", headers=admin_headers)
        assert resp.status_code == 204, resp.text

        assert _bound(app=app, org="globex") == {"accounts": [], "keys": [], "providers": []}
        assert _bound(app=app, org="initech") == {
            "accounts": ["initech-user"],
            "keys": ["initech-key"],
            "providers": ["initech-idp"],
        }

    def test_a_refused_delete_takes_nothing(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, two_orgs: None
    ):
        present(app.state.org_registry.home).set(actor="test", name="globex")
        before = _bound(app=app, org="globex")

        resp = client.delete(f"{ORGS}/globex", headers=admin_headers)

        assert (resp.status_code, resp.json()["code"]) == (409, "home_org")
        assert _bound(app=app, org="globex") == before
