#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_org_delete_cascade.py
#  Purpose:      Deleting an org deletes its accounts, API keys and sign-in providers, and nothing of another org's
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import errno
import threading
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scalo.secrets.exceptions import SecretNotFoundError

from dfe_engine.api.deps import _registries
from dfe_engine.api.v1 import accounts as accounts_routes
from dfe_engine.api.v1 import oidc_providers as provider_routes
from dfe_engine.api.v1 import orgs as orgs_routes
from dfe_engine.auth.api_keys import APIKeyStore
from dfe_engine.auth.groups import GroupStore
from dfe_engine.auth.oidc.models import OIDCProvider
from dfe_engine.orgs.credential_lock import CredentialLock
from dfe_engine.settings import DFESettings, SeedOrg
from tests.support.present import present
from tests.support.reauth import create_app_without_reauth
from tests.support.threads import join_or_fail, wait_until

ORGS = "/api/v1/orgs"
PASSWORD = "Correct-Horse-Battery-9"
DAMAGED_CREDENTIAL = "org: acme\norgs: [acme]\ndefault_org: acme\nlisteners: [http]\ntoken_id: [\n"


def _disk_full(*_args: object, **_kwargs: object) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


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
        real, enter = APIKeyStore._write, CredentialLock.__enter__
        reached = threading.Event()
        found_held: list[bool] = []
        revoked: list[None] = []

        def revoke() -> None:
            store.revoke(key.short_token)
            revoked.append(None)

        revoker = threading.Thread(target=revoke)

        def entered(lock):
            if threading.current_thread() is revoker:
                free = lock._thread.acquire(blocking=False)
                if free:
                    lock._thread.release()
                found_held.append(not free)
                reached.set()
            return enter(lock)

        def write(self, meta):
            if meta.name == "both" and revoker.ident is None:
                revoker.start()
                wait_until(lambda: reached.is_set() or not revoker.is_alive())
            return real(self, meta)

        monkeypatch.setattr(CredentialLock, "__enter__", entered)
        monkeypatch.setattr(APIKeyStore, "_write", write)
        assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204
        join_or_fail(revoker, seconds=60)

        assert (found_held, revoked, store.get("both")) == ([True], [None], None)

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


PROVIDERS = "/api/v1/auth/oidc-providers"
NOTHING = {"accounts": [], "keys": [], "providers": []}


def _leave(*, app: FastAPI, org: str, name: str) -> None:
    """Write an account and a sign-in provider of *org*, as one made during its delete is."""
    app.state.account_store.create(f"{org}-{name}", PASSWORD, org=org)
    app.state.oidc_provider_registry.create(
        f"{org}-{name}",
        OIDCProvider(issuer=f"https://{name}.example", org=org, type="generic"),
    )


class TestMadeDuringADelete:
    def test_goes_with_the_org(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        two_orgs: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        real = orgs_routes.delete_org_accounts

        def late(**kwargs):
            swept = real(**kwargs)
            _leave(app=app, org="globex", name="late")
            app.state.api_key_store.create("late", groups=["globex-admins"])
            return swept

        monkeypatch.setattr(orgs_routes, "delete_org_accounts", late)

        assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204
        assert _bound(app=app, org="globex") == NOTHING
        assert app.state.api_key_store.get("late") is None
        assert not app.state.oidc_rp.has_provider("globex-late")

    def test_a_new_org_takes_none_of_it(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, two_orgs: None
    ):
        assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204
        _leave(app=app, org="globex", name="left")

        assert client.post(ORGS, headers=admin_headers, json={"name": "globex"}).status_code == 201

        assert _bound(app=app, org="globex") == NOTHING
        assert _bound(app=app, org="initech")["accounts"] == ["initech-user"]

    def test_an_account_is_not_written_once_its_org_is_gone(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        two_orgs: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        real = accounts_routes.check_group_changes

        def gone(**kwargs):
            # The last check ahead of the write, so the org goes between the two.
            app.state.org_registry.delete("globex")
            return real(**kwargs)

        monkeypatch.setattr(accounts_routes, "check_group_changes", gone)

        resp = client.post(
            "/api/v1/auth/accounts",
            headers=admin_headers,
            json={
                "username": "late",
                "password": PASSWORD,
                "name": "L",
                "org": "globex",
                "groups": ["globex-viewers"],
            },
        )

        assert (resp.status_code, resp.json()["code"]) == (422, "unknown_org")
        assert app.state.account_store.get("late") is None

    def test_a_provider_is_not_written_once_its_org_is_gone(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        two_orgs: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        real = provider_routes._store_secret

        def gone(**kwargs):
            real(**kwargs)
            app.state.org_registry.delete("globex")

        monkeypatch.setattr(provider_routes, "_store_secret", gone)

        resp = client.post(
            PROVIDERS,
            headers=admin_headers,
            json={
                "name": "late",
                "type": "generic",
                "org": "globex",
                "issuer": "https://late.example",
                "client_id": "c",
                "client_secret": "s",
            },
        )

        assert (resp.status_code, resp.json()["code"]) == (422, "unknown_org")
        assert app.state.oidc_provider_registry.get("late") is None
        with pytest.raises(SecretNotFoundError):
            app.state.dfe_secrets.get("oidc/late/client_secret")


class TestKeysAndTheirFiles:
    def test_takes_the_provider_id_of_its_group_off_keys(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, two_orgs: None
    ):
        app.state.group_store.update("globex-admins", source_provider="okta", source_id="g-123")
        store = app.state.api_key_store
        store.create("only", groups=["g-123"])
        store.create("both", groups=["dfe-viewers", "g-123"])

        assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204

        assert (store.get("only"), present(store.get("both")).groups) == (None, ["dfe-viewers"])

    def test_a_damaged_key_file_stops_a_delete_before_it_changes_anything(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, two_orgs: None
    ):
        before = _bound(app=app, org="globex")
        damaged = app.state.api_key_store._keys_dir / "broken.yaml"
        damaged.write_text("groups: [", encoding="utf-8")

        resp = client.delete(f"{ORGS}/globex", headers=admin_headers)

        damaged.unlink()
        assert resp.status_code == 503, resp.text
        assert "'broken.yaml'" in resp.json()["detail"]
        assert _bound(app=app, org="globex") == before
        assert app.state.org_registry.get("globex") is not None

    @pytest.mark.parametrize("kind", ["key", "credential"])
    def test_a_damaged_file_stops_only_the_create_it_could_name(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        two_orgs: None,
        kind: str,
    ):
        directory, text = {
            "key": (app.state.api_key_store._keys_dir, "groups: [acme-admins"),
            "credential": (app.state.org_registry.ingest_credentials._dir, DAMAGED_CREDENTIAL),
        }[kind]
        damaged = directory / "broken.yaml"
        damaged.write_text(text, encoding="utf-8")
        real = orgs_routes.store_hunt_tenant_ids
        hunts_written = []

        def recording(hunts: Any, org: str, *args: Any) -> Any:
            hunts_written.append(org)
            return real(hunts, org, *args)

        monkeypatch.setattr(orgs_routes, "store_hunt_tenant_ids", recording)

        other = client.post(ORGS, headers=admin_headers, json={"name": "beta"})
        named = client.post(ORGS, headers=admin_headers, json={"name": "acme"})

        damaged.unlink()
        assert other.status_code == 201, other.text
        assert named.status_code == 503, named.text
        assert "'broken.yaml'" in named.json()["detail"]
        assert app.state.org_registry.get("acme") is None
        assert hunts_written == ["beta"]

    @pytest.mark.parametrize(
        ("store", "attribute"),
        [
            ("oidc_provider_registry", "_dir"),
            ("account_store", "_dir"),
        ],
        ids=["provider", "account"],
    )
    def test_a_damaged_provider_or_account_file_is_judged_as_a_key_file_is(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        two_orgs: None,
        store: str,
        attribute: str,
    ):
        before = _bound(app=app, org="globex")
        # Left for an org with no record, so its create has a provider to unlink and remove.
        app.state.oidc_provider_registry.create(
            "beta-idp", OIDCProvider(issuer="https://beta.example", org="beta", type="generic")
        )
        damaged = getattr(getattr(app.state, store), attribute) / "broken.yaml"
        damaged.write_text("org: [acme", encoding="utf-8")

        deleted = client.delete(f"{ORGS}/globex", headers=admin_headers)
        other = client.post(ORGS, headers=admin_headers, json={"name": "beta"})
        named = client.post(ORGS, headers=admin_headers, json={"name": "acme"})

        damaged.unlink()
        for resp in (deleted, named):
            assert resp.status_code == 503, resp.text
            assert "'broken.yaml'" in resp.json()["detail"]
        assert _bound(app=app, org="globex") == before
        assert app.state.org_registry.get("globex") is not None
        assert other.status_code == 201, other.text
        assert app.state.oidc_provider_registry.get("beta-idp") is None

    @pytest.mark.parametrize(
        "content", [b"", "groups: [acme-admins".encode("utf-16")], ids=["empty", "utf-16"]
    )
    def test_a_key_file_nothing_can_be_told_from_stops_a_create(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, content: bytes
    ):
        damaged = app.state.api_key_store._keys_dir / "broken.yaml"
        damaged.write_bytes(content)

        resp = client.post(ORGS, headers=admin_headers, json={"name": "acme"})

        damaged.unlink()
        assert resp.status_code == 503, resp.text
        assert "'broken.yaml'" in resp.json()["detail"]
        assert app.state.org_registry.get("acme") is None

    def test_a_create_revokes_the_ingest_tokens_left_under_the_name(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient
    ):
        credential = f"{ORGS}/acme/ingest-credentials/agents"
        client.post(ORGS, headers=admin_headers, json={"name": "acme"})
        minted = client.put(
            credential,
            headers={**admin_headers, "If-None-Match": "*"},
            json={"listeners": ["http"]},
        )
        token = minted.json()["token"]
        assert token in app.state.dfe_secrets.get("ingest/bearer-tokens/http")
        # The record goes and the credential stays, as when the record is lost.
        (app.state.org_registry._dir / "acme.yaml").unlink()

        resp = client.post(ORGS, headers=admin_headers, json={"name": "acme"})

        assert resp.status_code == 201, resp.text
        assert client.get(credential, headers=admin_headers).status_code == 404
        assert token not in (app.state.dfe_secrets.get_or_none("ingest/bearer-tokens/http") or "")


def _attributed(*, app: FastAPI, org: str) -> list[bool]:
    """Whether *org*'s two groups and its account each have sensitive attributes."""
    groups = app.state.group_sensitive_attributes
    return [
        bool(groups.get(f"{org}-admins")),
        bool(groups.get(f"{org}-viewers")),
        bool(app.state.account_sensitive_attributes.get(f"{org}-user")),
    ]


def _attribute(*, app: FastAPI, org: str) -> None:
    for name in (f"{org}-admins", f"{org}-viewers"):
        app.state.group_sensitive_attributes.put(name, {"clearance": "high"})
    app.state.account_sensitive_attributes.put(f"{org}-user", {"clearance": "high"})


class TestSensitiveAttributes:
    @pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut_after_the_unlink"])
    def test_an_org_delete_takes_them(
        self,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        two_orgs: None,
        monkeypatch: pytest.MonkeyPatch,
        cut: bool,
    ):
        for org in ("globex", "initech"):
            _attribute(app=app, org=org)
        app.state.group_store.add_member("dfe-viewers", "globex-user")
        remove = app.state.account_store.delete

        def remove_then_stop(username: str, **kwargs: Any) -> None:
            remove(username, **kwargs)
            raise OSError("interrupted")

        if cut:
            monkeypatch.setattr(app.state.account_store, "delete", remove_then_stop)

        resp = client.delete(f"{ORGS}/globex", headers=admin_headers)

        assert (resp.status_code == 204) is not cut, resp.text
        assert app.state.account_store.get("globex-user") is None
        assert "globex-user" not in app.state.group_store.get("dfe-viewers").members
        # The cut delete stops at the account, before the org's groups go.
        assert _attributed(app=app, org="globex") == [cut, cut, False]
        assert _attributed(app=app, org="initech") == [True, True, True]

    def test_a_new_org_takes_none_left_under_its_name(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient
    ):
        app.state.account_store.create("globex-user", PASSWORD, org="globex")
        _attribute(app=app, org="globex")

        resp = client.post(ORGS, headers=admin_headers, json={"name": "globex"})

        assert resp.status_code == 201, resp.text
        assert _attributed(app=app, org="globex") == [False, False, False]


class TestStoredPasswords:
    def test_an_org_delete_takes_its_clickhouse_passwords(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient, two_orgs: None
    ):
        secrets = app.state.dfe_secrets
        paths = ["ch/orgs/globex", "ch/groups/globex-admins", "ch/groups/globex-viewers"]
        for path in [*paths, "ch/orgs/initech"]:
            secrets.put(path, "old-password")

        assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204

        assert [secrets.exists(path) for path in paths] == [False, False, False]
        assert secrets.exists("ch/orgs/initech")

    def test_a_new_org_takes_no_password_left_from_an_earlier_one(
        self, admin_headers: dict[str, str], app: FastAPI, client: TestClient
    ):
        secrets = app.state.dfe_secrets
        secrets.put("ch/orgs/globex", "old-password")

        assert client.post(ORGS, headers=admin_headers, json={"name": "globex"}).status_code == 201

        assert not secrets.exists("ch/orgs/globex")


class TestSeedAfterADeadDelete:
    @staticmethod
    def _dead_delete(
        *,
        admin_headers: dict[str, str],
        app: FastAPI,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Delete acme with its group files refusing every write, as a full disk does."""
        assert client.post(ORGS, headers=admin_headers, json={"name": "acme"}).status_code == 201
        app.state.account_store.create("free", PASSWORD, groups=["acme-admins"])
        app.state.group_store.add_member("acme-admins", "free")
        with monkeypatch.context() as patch:
            for method in ("delete", "update", "remove_member"):
                patch.setattr(GroupStore, method, _disk_full)
            assert client.delete(f"{ORGS}/acme", headers=admin_headers).status_code == 500
        assert app.state.group_store.get("acme-admins").members == ["free"]

    @pytest.mark.parametrize("disk", ["freed", "still full"])
    def test_the_seed_finishes_the_delete_or_leaves_the_org_unmade(
        self,
        disk: str,
        admin_headers: dict[str, str],
        api_settings: DFESettings,
        app: FastAPI,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ):
        self._dead_delete(
            admin_headers=admin_headers, app=app, client=client, monkeypatch=monkeypatch
        )
        app.state.account_store.create("acme-user", PASSWORD, org="acme")
        _attribute(app=app, org="acme")
        api_settings.orgs.seed_orgs = [SeedOrg(name="acme")]
        if disk == "still full":
            monkeypatch.setattr(GroupStore, "delete", _disk_full)

        _registries.clear()
        again = create_app_without_reauth(settings=api_settings)
        with TestClient(again):
            seeded = again.state.org_registry.get("acme") is not None
            members = again.state.group_store.get("acme-admins").members
            attributed = _attributed(app=again, org="acme")
        _registries.clear()

        assert (seeded, members, attributed) == (
            (True, [], [False, False, False])
            if disk == "freed"
            else (False, ["free"], [True, True, True])
        )


def test_a_password_that_will_not_delete_fails_the_create_and_not_the_delete(
    admin_headers: dict[str, str],
    app: FastAPI,
    client: TestClient,
    two_orgs: None,
    monkeypatch: pytest.MonkeyPatch,
):
    real = app.state.dfe_secrets.delete

    def delete(path: str) -> None:
        if path.startswith("ch/"):
            raise RuntimeError("store is read-only")
        real(path)

    monkeypatch.setattr(app.state.dfe_secrets, "delete", delete)

    assert client.delete(f"{ORGS}/globex", headers=admin_headers).status_code == 204
    again = client.post(ORGS, headers=admin_headers, json={"name": "globex"})

    assert again.status_code >= 500, again.text
    assert app.state.org_registry.get("globex") is None
