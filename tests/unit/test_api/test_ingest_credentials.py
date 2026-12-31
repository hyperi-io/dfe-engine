#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_ingest_credentials.py
#  Purpose:      Tests for an org's ingest credentials and your org
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for /api/v1/orgs/{org}/ingest-credentials, and the default org's reservation.

A credential's token is minted once and comes back once. Its binding reaches the
receiver's overlay as tenant ids, and its ``<id>:<token>`` line reaches the bearer
secret of every listener it is scoped to. A listener stays closed after its last
credential goes, until an operator opens it.
"""

import asyncio
import errno
import functools
import json
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest
from dulwich import porcelain
from fastapi.testclient import TestClient
from scalo.logger import logger
from scalo.metrics import create_metrics
from scalo.secrets import SecretsError

from dfe_engine.api.deps import _registries, get_source_registry
from dfe_engine.api.v1 import governance as governance_api
from dfe_engine.api.v1 import ingest as ingest_api
from dfe_engine.api.v1 import ingest_credentials as credentials_api
from dfe_engine.api.v1 import orgs as orgs_api
from dfe_engine.api.v1 import sources as sources_api
from dfe_engine.appmgmt import appconfig, catalogue, contract, derived, instances
from dfe_engine.gitcrud import ConcurrencyConflictError, GitCrud, default_registry
from dfe_engine.gitcrud.engine import get_path, set_path
from dfe_engine.gitops.repo import (
    GitopsRefusedError,
    GitopsRemoteError,
    GitopsRepo,
    GitopsUnavailableError,
)
from dfe_engine.governance import PolicyStore
from dfe_engine.kafka.topics import TopicEnsureResult
from dfe_engine.kube_health import KubeMetrics, kube_health
from dfe_engine.orgs import ingest_tokens
from dfe_engine.orgs import token_listeners as listener_store
from dfe_engine.orgs.credential_lock import CredentialLock, CredentialLockError
from dfe_engine.orgs.home import PLAIN_FILE
from dfe_engine.orgs.ingest_credentials import (
    BEARER_LISTENERS,
    LISTENER_SECTIONS,
    SYNTHETIC_DATA_CREDENTIAL,
    IngestCredential,
    IngestCredentialRegistry,
    IngestListener,
    RelayScope,
    RelayWrites,
)
from dfe_engine.orgs.ingest_tokens import (
    BEARER_SECRET_PREFIX,
    CREDENTIAL_SECRET_PREFIX,
    bearer_secret_path,
    credential_secret_path,
    resync_bearer_tokens,
    store_token,
    sync_bearer_tokens,
)
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.orgs.token_listeners import PLAIN_FILE as LISTENERS_FILE
from dfe_engine.orgs.token_listeners import TokenListenerStore, UnreadableListenersError
from dfe_engine.secrets import SecretNameHeldError
from dfe_engine.settings import IngestSettings, WecSettings, _get_env_overrides
from dfe_engine.source import registry as source_registry
from dfe_engine.source.core_sources import seed_core_sources
from dfe_engine.source.registry import SourceRegistry
from dfe_engine.source.site_writes import SourceBoundError
from dfe_engine.yaml_utils import yaml_load_string
from tests.support.accounts import session_token
from tests.support.deploy_remote import seeded_remote
from tests.support.held_callers import caller_in_group, define_role
from tests.support.local_kube_api import (
    NAMESPACE,
    SECRET,
    local_kube_api,
    mirror_for,
)
from tests.support.org_groups import seed_org_group
from tests.support.present import present
from tests.support.reauth import create_app_without_reauth
from tests.support.receiver_contract import mount_receiver
from tests.unit.test_api.test_app_contracts import _deploy_vrl

BASE = "/api/v1/orgs/acme/ingest-credentials"
CREATE = {"If-None-Match": "*"}
RECEIVER_OVERLAY = "dfe-receiver-main-values"
RECEIVER_APP = "/api/v1/apps/dfe-receiver/main"
FETCHER_OVERLAY = "dfe-fetcher-main-values"


@pytest.fixture
def orgs(client, admin_headers) -> None:
    """Two tenant-fenced orgs: acme with tenant ids of its own, beta with its name."""
    for body in ({"name": "acme", "org_ids": ["acme-prod", "acme-dev"]}, {"name": "beta"}):
        resp = client.post("/api/v1/orgs", json=body, headers=admin_headers)
        assert resp.status_code == 201, resp.text


def _name_your_org(client, headers, name):
    """Name *name* as your org, as the console's first naming sends it."""
    return client.put(
        "/api/v1/system/organisation",
        json={"name": name},
        headers={**headers, "If-None-Match": "*"},
    )


def _create(client, headers, name="agents", **body):
    return client.put(f"{BASE}/{name}", json=body, headers={**headers, **CREATE})


def _secret(app, path: str) -> str | None:
    return app.state.dfe_secrets.get_or_none(path)


def _stored_tokens(app, name: str) -> list[str]:
    """Every token the file backend holds for credential *name*, under any of its mints."""
    root = Path(app.state.settings.secrets.path) / CREDENTIAL_SECRET_PREFIX
    return sorted(path.read_text(encoding="utf-8") for path in root.glob(f"{name}@*"))


def _bearer(app, listener: str) -> str:
    value = _secret(app, bearer_secret_path(listener))
    assert value is not None, f"no bearer secret for {listener}"
    return value


class TestApplyCreates:
    def test_a_create_mints_the_token_once(self, client, app, admin_headers, orgs):
        resp = _create(client, admin_headers, orgs=["acme", "beta"], listeners=["http", "otlp"])

        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["token"]
        assert body["dry_run"] is False
        assert {k: body[k] for k in ("name", "org", "orgs", "default_org", "listeners")} == {
            "name": "agents",
            "org": "acme",
            "orgs": ["acme", "beta"],
            "default_org": "acme",
            "listeners": ["http", "otlp"],
        }
        assert resp.headers["ETag"]
        assert _stored_tokens(app, "agents") == [body["token"]]

        read = client.get(f"{BASE}/agents", headers=admin_headers)
        assert read.status_code == 200
        assert "token" not in read.json()
        assert read.headers["ETag"] == resp.headers["ETag"]

    def test_the_token_reaches_the_bearer_secret_of_each_listener_it_is_scoped_to(
        self, client, app, admin_headers, orgs
    ):
        token = _create(client, admin_headers, listeners=["http"]).json()["token"]

        assert _secret(app, bearer_secret_path("http")) == f"agents:{token}\n"
        assert token not in _bearer(app, "otlp")

    def test_unset_fields_bind_the_owning_org_on_every_listener(self, client, admin_headers, orgs):
        body = _create(client, admin_headers).json()

        assert (body["orgs"], body["default_org"]) == (["acme"], "acme")
        assert body["listeners"] == ["http", "grpc", "otlp", "splunk_hec", "prometheus_rw"]

    def test_a_create_with_no_precondition_is_428(self, client, admin_headers, orgs):
        resp = client.put(f"{BASE}/agents", json={}, headers=admin_headers)

        assert resp.status_code == 428
        assert resp.json()["code"] == "precondition_required"

    def test_an_id_another_org_holds_is_409(self, client, admin_headers, orgs):
        _create(client, admin_headers)

        resp = client.put(
            "/api/v1/orgs/beta/ingest-credentials/agents",
            json={},
            headers={**admin_headers, **CREATE},
        )

        assert resp.status_code == 409
        assert resp.json()["code"] == "credential_id_taken"

    def test_the_engine_s_synthetic_data_id_is_409(self, client, admin_headers, orgs):
        resp = _create(client, admin_headers, name=SYNTHETIC_DATA_CREDENTIAL)

        assert (resp.status_code, resp.json()["code"]) == (409, "credential_id_taken")

    def test_creating_one_that_exists_is_412(self, client, admin_headers, orgs):
        _create(client, admin_headers)

        assert _create(client, admin_headers).status_code == 412

    def test_an_id_the_receiver_could_not_key_is_422(self, client, admin_headers, orgs):
        resp = _create(client, admin_headers, name="-agents")

        assert resp.status_code == 422
        assert resp.json()["code"] == "invalid_credential_id"

    def test_an_org_that_does_not_exist_is_404(self, client, admin_headers):
        resp = client.put(
            "/api/v1/orgs/nobody/ingest-credentials/agents",
            json={},
            headers={**admin_headers, **CREATE},
        )

        assert resp.status_code == 404

    def test_a_dry_run_mints_and_stores_nothing(self, client, app, admin_headers, orgs):
        resp = client.put(
            f"{BASE}/agents?dry_run=true", json={}, headers={**admin_headers, **CREATE}
        )

        assert resp.status_code == 200, resp.text
        assert (resp.json()["dry_run"], resp.json()["token"]) == (True, None)
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
        assert _stored_tokens(app, "agents") == []


class TestClampRefusal:
    """A binding the receiver would refuse, or clamp every record away from, is 422."""

    def test_a_default_org_outside_the_binding_is_422(self, client, admin_headers, orgs):
        resp = _create(client, admin_headers, orgs=["acme"], default_org="beta")

        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "invalid_binding"
        assert [e["field"] for e in body["errors"]] == ["default_org"]

    def test_an_org_that_is_not_registered_is_422(self, client, admin_headers, orgs):
        resp = _create(client, admin_headers, orgs=["acme", "victim"])

        assert resp.status_code == 422
        assert [e["field"] for e in resp.json()["errors"]] == ["orgs.1"]

    def test_a_binding_without_the_owning_org_is_422(self, client, admin_headers, orgs):
        resp = _create(client, admin_headers, orgs=["beta"], default_org="beta")

        assert resp.status_code == 422
        assert [e["field"] for e in resp.json()["errors"]] == ["orgs"]

    def test_every_problem_is_named_at_once(self, client, admin_headers, orgs):
        resp = _create(
            client,
            admin_headers,
            orgs=["acme", "acme", "victim"],
            default_org="victim",
            listeners=["http", "http"],
        )

        fields = sorted(e["field"] for e in resp.json()["errors"])
        assert fields == ["listeners", "orgs.1", "orgs.2"]

    def test_a_refused_binding_mints_nothing(self, client, app, admin_headers, orgs):
        _create(client, admin_headers, orgs=["acme"], default_org="beta")

        assert _stored_tokens(app, "agents") == []


class TestApplyUpdates:
    def test_an_update_keeps_the_token_and_changes_the_binding(
        self, client, app, admin_headers, orgs
    ):
        created = _create(client, admin_headers, listeners=["http"])
        token = created.json()["token"]

        resp = client.put(
            f"{BASE}/agents",
            json={"orgs": ["acme", "beta"], "listeners": ["otlp"]},
            headers={**admin_headers, "If-Match": created.headers["ETag"]},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["token"] is None
        assert resp.json()["orgs"] == ["acme", "beta"]
        assert resp.json()["created_at"] == created.json()["created_at"]
        assert _stored_tokens(app, "agents") == [token]
        assert _secret(app, bearer_secret_path("otlp")) == f"agents:{token}\n"
        assert token not in _bearer(app, "http")

    def test_a_stale_etag_is_412(self, client, admin_headers, orgs):
        _create(client, admin_headers)

        resp = client.put(f"{BASE}/agents", json={}, headers={**admin_headers, "If-Match": '"x"'})

        assert resp.status_code == 412
        assert resp.json()["code"] == "etag_mismatch"


class TestDeleteAndRotate:
    def test_a_deleted_credential_s_token_leaves_every_secret(
        self, client, app, admin_headers, orgs
    ):
        created = _create(client, admin_headers)
        token = created.json()["token"]

        resp = client.delete(
            f"{BASE}/agents", headers={**admin_headers, "If-Match": created.headers["ETag"]}
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["dry_run"] is False
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
        assert _stored_tokens(app, "agents") == []
        assert token not in _bearer(app, "http")

    def test_a_delete_needs_if_match(self, client, admin_headers, orgs):
        _create(client, admin_headers)

        assert client.delete(f"{BASE}/agents", headers=admin_headers).status_code == 428

    def test_a_dry_run_delete_keeps_it(self, client, admin_headers, orgs):
        created = _create(client, admin_headers)

        resp = client.delete(
            f"{BASE}/agents?dry_run=true",
            headers={**admin_headers, "If-Match": created.headers["ETag"]},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["dry_run"] is True
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 200

    def test_a_rotate_replaces_the_token_and_keeps_the_binding(
        self, client, app, admin_headers, orgs
    ):
        created = _create(client, admin_headers, listeners=["http"]).json()

        resp = client.post(f"{BASE}/agents/rotate", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        token = resp.json()["token"]
        assert token
        assert token != created["token"]
        assert resp.json()["orgs"] == created["orgs"]
        assert _secret(app, bearer_secret_path("http")) == f"agents:{token}\n"
        assert _stored_tokens(app, "agents") == [token]

    def test_a_dry_run_rotate_mints_nothing(self, client, app, admin_headers, orgs):
        created = _create(client, admin_headers).json()

        resp = client.post(f"{BASE}/agents/rotate?dry_run=true", headers=admin_headers)

        assert resp.json()["token"] is None
        assert _stored_tokens(app, "agents") == [created["token"]]


def _first_write_lands_before(monkeypatch, app, method: str, write: Callable[[], None]) -> None:
    """Make *write* land the moment the route calls the registry's *method*, as another replica's would."""
    credentials = app.state.org_registry.ingest_credentials
    real = getattr(credentials, method)

    def racing(*args, **kwargs):
        monkeypatch.setattr(credentials, method, real)
        write()
        return real(*args, **kwargs)

    monkeypatch.setattr(credentials, method, racing)


@pytest.fixture
def acme_admin(client, app, admin_headers, api_settings, orgs) -> dict[str, str]:
    """A user holding the admin role in acme alone."""
    if app.state.account_store.get("acme-admin") is None:
        app.state.account_store.create("acme-admin", "pw-acme-admin")
    seed_org_group(
        app=app, members=["acme-admin"], name="acme-ops", roles=["admin"], scope="org:acme"
    )
    token = session_token(app, api_settings, {"sub": "acme-admin", "org_id": "default"})
    return {"Authorization": f"Bearer {token}"}


def _reads_acme_alone(app, api_settings) -> TestClient:
    """A caller who writes ingest credentials everywhere, and reads acme's alone."""
    define_role(app, "acme_reader", ["org:read"], scoped=True)
    define_role(app, "ingest_writer", ["org:ingest_credentials:write"], scoped=False)
    roles = ["acme_reader", "ingest_writer"]
    return caller_in_group(app, api_settings, "tenant", roles=roles, org_ids=["acme"])


class TestBindingAnotherOrg:
    """Binding an org through the body takes ``org:write`` there, as the path org does."""

    def test_an_org_admin_may_not_bind_an_org_it_does_not_hold(
        self, client, app, admin_headers, acme_admin
    ):
        resp = _create(client, acme_admin, orgs=["acme", "beta"])

        assert resp.status_code == 403, resp.text
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
        assert _stored_tokens(app, "agents") == []

    def test_an_org_admin_may_not_widen_a_binding_to_another_org(
        self, client, admin_headers, acme_admin
    ):
        created = _create(client, admin_headers)

        resp = client.put(
            f"{BASE}/agents",
            json={"orgs": ["acme", "beta"]},
            headers={**acme_admin, "If-Match": created.headers["ETag"]},
        )

        assert resp.status_code == 403, resp.text
        assert client.get(f"{BASE}/agents", headers=admin_headers).json()["orgs"] == ["acme"]

    def test_an_org_admin_may_bind_its_own_org(self, client, admin_headers, acme_admin):
        _close(client, admin_headers)

        resp = _create(client, acme_admin)

        assert resp.status_code == 201, resp.text
        assert resp.json()["orgs"] == ["acme"]

    def test_a_system_admin_may_bind_any_org(self, client, admin_headers, orgs):
        resp = _create(client, admin_headers, orgs=["acme", "beta"])

        assert resp.status_code == 201, resp.text
        assert resp.json()["orgs"] == ["acme", "beta"]


class TestWritingAStoredBinding:
    """A stored credential is written only by a caller who may write every org it covers."""

    @pytest.mark.parametrize("query", ["", "?dry_run=true"], ids=["real", "dry-run"])
    def test_an_org_admin_needs_every_org_it_covers(
        self, client, app, admin_headers, acme_admin, query
    ):
        made = _create(client, admin_headers, orgs=["acme", "beta"])
        etag = made.headers["ETag"]
        url = f"{BASE}/agents"
        matched = {**acme_admin, "If-Match": etag}
        token = _stored_tokens(app, "agents")

        rotated = client.post(f"{url}/rotate{query}", headers=matched)
        deleted = _delete(client, acme_admin, "agents", etag, query)
        narrowed = client.put(f"{url}{query}", json={}, headers=matched)
        absent = client.put(f"{BASE}/other{query}", json={}, headers=matched)

        assert (rotated.status_code, deleted.status_code) == (404, 404), rotated.text
        assert narrowed.status_code == absent.status_code == 412, narrowed.text
        assert client.get(url, headers=admin_headers).headers["ETag"] == etag
        assert _stored_tokens(app, "agents") == token

    @pytest.mark.parametrize(
        "naming",
        [
            lambda org: {"orgs": ["acme", org]},
            lambda org: {"default_org": org},
        ],
        ids=["orgs", "default-org"],
    )
    def test_an_org_not_held_answers_as_one_that_is_not_there(self, client, acme_admin, naming):
        registered = _create(client, acme_admin, **naming("beta"))
        unknown = _create(client, acme_admin, **naming("nope"))

        assert registered.status_code == unknown.status_code == 403, unknown.text
        assert registered.json()["code"] == unknown.json()["code"]
        assert unknown.json()["detail"] == registered.json()["detail"].replace("beta", "nope")


# Columns: the caller's role, the request, then whether authorization lets it through.
_ROLE_REACH = [
    pytest.param("ingest_admin", "GET", BASE, None, True, id="ingest-list"),
    pytest.param("ingest_admin", "PUT", f"{BASE}/feed", {}, True, id="ingest-create"),
    pytest.param("ingest_admin", "POST", f"{BASE}/agents/rotate", None, True, id="ingest-rotate"),
    pytest.param("ingest_admin", "DELETE", f"{BASE}/agents", None, True, id="ingest-delete"),
    pytest.param("ingest_admin", "POST", "/api/v1/sources", "source", True, id="source-create"),
    pytest.param(
        "ingest_admin", "PUT", "/api/v1/sources/test-source", "source", True, id="source-edit"
    ),
    pytest.param("ingest_admin", "POST", "/api/v1/orgs", {"name": "gamma"}, False, id="org-create"),
    pytest.param("ingest_admin", "DELETE", "/api/v1/orgs/beta", None, False, id="org-delete"),
    pytest.param("ingest_admin", "GET", "/api/v1/hunts/status", None, False, id="hunts"),
    pytest.param(
        "ingest_admin", "POST", "/api/v1/queries/views/any/execute", {}, False, id="queries"
    ),
    pytest.param("ingest_admin", "GET", "/api/v1/helm/files", None, False, id="helm"),
    pytest.param("infra_admin", "PUT", f"{BASE}/feed", {}, True, id="infra-admin-ingest-create"),
    pytest.param("org_writer", "PUT", f"{BASE}/feed", {}, False, id="org-write-alone"),
]


class TestTheIngestAdminRole:
    """``ingest_admin`` reaches ingest credentials and source edits, and nothing else."""

    @pytest.mark.parametrize(("role", "method", "path", "body", "allowed"), _ROLE_REACH)
    def test_what_authorization_lets_through(
        self,
        client,
        app,
        api_settings,
        admin_headers,
        orgs,
        sample_source,
        role,
        method,
        path,
        body,
        allowed,
    ):
        assert _create(client, admin_headers).status_code == 201
        define_role(app, "org_writer", ["org:read", "org:write"], scoped=False)
        caller = caller_in_group(app, api_settings, "machine-feed", roles=[role], org_ids=[])
        json = sample_source if body == "source" else body

        resp = caller.request(method, path, json=json, headers=CREATE if method == "PUT" else {})

        if allowed:
            assert resp.status_code not in (401, 403), resp.text
            assert resp.status_code < 500, resp.text
        else:
            assert resp.status_code == 403, resp.text

    def test_the_default_group_grants_it(self, client, app):
        assert present(app.state.group_store.get("dfe-ingest")).roles == ["ingest_admin"]


class TestADisabledOrg:
    def test_its_tokens_stop_authenticating_until_it_is_enabled_again(
        self, client, app, admin_headers, orgs
    ):
        token = _create(client, admin_headers).json()["token"]

        disabled = client.put("/api/v1/orgs/acme", json={"enabled": False}, headers=admin_headers)

        assert disabled.status_code == 200, disabled.text
        assert token not in _bearer(app, "http")
        assert _stored_tokens(app, "agents") == [token]

        enabled = client.put("/api/v1/orgs/acme", json={"enabled": True}, headers=admin_headers)

        assert enabled.status_code == 200, enabled.text
        assert _bearer(app, "http") == f"agents:{token}\n"

    def test_a_credential_write_while_it_is_disabled_reaches_no_listener(
        self, client, app, admin_headers, orgs
    ):
        client.put("/api/v1/orgs/acme", json={"enabled": False}, headers=admin_headers)

        token = _create(client, admin_headers).json()["token"]

        assert token not in _bearer(app, "http")


class TestReads:
    def test_the_list_is_the_org_s_own_and_never_a_token(self, client, admin_headers, orgs):
        _create(client, admin_headers)
        client.put(
            "/api/v1/orgs/beta/ingest-credentials/beta-hec",
            json={},
            headers={**admin_headers, **CREATE},
        )

        page = client.get(BASE, headers=admin_headers).json()

        assert [c["name"] for c in page["items"]] == ["agents"]
        assert page["next_page_token"] is None
        assert "token" not in page["items"][0]

    def test_another_org_s_credential_is_not_found_here(self, client, admin_headers, orgs):
        client.put(
            "/api/v1/orgs/beta/ingest-credentials/beta-hec",
            json={},
            headers={**admin_headers, **CREATE},
        )

        assert client.get(f"{BASE}/beta-hec", headers=admin_headers).status_code == 404

    def test_the_list_pages(self, client, admin_headers, orgs):
        for name in ("a1", "a2", "a3"):
            _create(client, admin_headers, name=name)

        first = client.get(f"{BASE}?page_size=2", headers=admin_headers).json()
        rest = client.get(
            f"{BASE}?page_size=2&page_token={first['next_page_token']}", headers=admin_headers
        ).json()

        assert [c["name"] for c in first["items"] + rest["items"]] == ["a1", "a2", "a3"]

    def test_a_viewer_cannot_mint_one(self, client, viewer_headers, orgs):
        resp = client.put(f"{BASE}/agents", json={}, headers={**viewer_headers, **CREATE})

        assert resp.status_code == 403


def _wire(app, tmp_path, remote: tuple[Path, str] | None = None) -> GitCrud:
    """A real deploy repo carrying a deployed receiver, pushing to *remote* when given."""
    app.state.settings.env = "dev"
    app.state.settings.deployment.target = "kubernetes"
    app.state.settings.ingest.relay_ready = True
    url, branch = remote or ("", "main")
    repo = GitopsRepo(
        local_path=str(tmp_path / "deploy"),
        repo_url=str(url),
        branch=branch,
        push=remote is not None,
    )
    gc = GitCrud(repo, default_registry())
    app.state.gitcrud = gc
    app.state.org_registry.token_listeners = TokenListenerStore(
        config_dir=Path(app.state.settings.config_dir), crud=gc
    )
    app.state.policy_store = PolicyStore(gc)
    gc.put(
        "helmvars",
        RECEIVER_OVERLAY,
        {"deploy": {"service": "dfe-receiver", "instance": "main"}},
        "test",
        message="test: deploy receiver",
    )
    return gc


def _fetcher_overlay(site: str, service: str = "dfe-fetcher") -> dict:
    """An overlay of *service* that sets *site* each way signed files take one, or takes none."""
    doc = {"deploy": {"service": service, "instance": "main"}}
    if not site:
        return doc
    writes = [{"org": "acme", "sources": ["dns"]}]
    signed = {"signed_files": {"path": "/landing", "sites": {site: {"writes": writes}}}}
    env = "DFE_FETCHER_SIGNED_FILES"
    return doc | {
        "config": signed,
        "configOverrides": signed,
        "extraEnv": {
            env: f"{{sites: {{{site}: {{}}}}}}",
            f"{env}__SITES": f"{{{site}: {{}}}}",
            f"{env}__SITES__{site.upper()}__PUBLIC_KEYS_FILE": "/keys",
            f"{env}__PATH": "/landing",
            "LANG": f"C\n{env}__SITES__{site.upper()}={{}}",
        },
    }


def _engineer(app, api_settings) -> TestClient:
    """A caller who writes every overlay and action, and holds no org."""
    granted = ["helmvars:*", "governance:*", "action:*", "deployment:write"]
    define_role(app, "engineer", granted, scoped=False)
    return caller_in_group(app, api_settings, "engineer", roles=["engineer"], org_ids=[])


class TestAComposeWriteNamesTheRestart:
    """The receiver turns auth on or off on its gRPC ports at a start, so the answer names it."""

    def test_each_write_that_moves_the_mode_answers_with_the_command(
        self, client, app, admin_headers, orgs, tmp_path, otel
    ):
        gc = _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        appconfig.render_and_report(gc, app.state.settings)

        created = _create(client, admin_headers, listeners=["grpc"]).json()
        deleted = _delete(client, admin_headers).json()
        previewed = client.post(f"{LISTENERS}/grpc/open?dry_run=true", headers=admin_headers)
        # The receiver restarts on the closed listener, and the list reads that it has.
        otel.started = time.time() + 1
        _restarts(client, admin_headers)
        opened = client.post(f"{LISTENERS}/grpc/open", headers=admin_headers).json()

        assert "dfe-receiver" in " ".join(created["restart_required"])
        assert deleted["restart_required"] == []
        assert previewed.json()["restart_required"] == []
        assert "dfe-receiver" in " ".join(opened["restart_required"])

    def test_a_delete_names_the_restart_for_a_mode_the_receiver_has_not_rendered(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        app.state.settings.deployment.target = "docker"
        appconfig.render_and_report(gc, app.state.settings)
        app.state.settings.deployment.target = "kubernetes"
        _create(client, admin_headers, listeners=["grpc"])
        app.state.settings.deployment.target = "docker"

        deleted = _delete(client, admin_headers).json()

        assert "dfe-receiver" in " ".join(deleted["restart_required"])

    def test_an_org_update_answers_with_the_command(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        appconfig.render_and_report(gc, app.state.settings)
        _create(client, admin_headers, listeners=["grpc"])
        _disable(client, admin_headers)
        client.post(f"{LISTENERS}/grpc/open", headers=admin_headers)

        enabled = client.put(
            "/api/v1/orgs/acme", json={"enabled": True}, headers=admin_headers
        ).json()

        assert "dfe-receiver" in " ".join(enabled["restart_required"])
        assert enabled["apps_sync_error"] is None

    def test_each_answer_says_when_the_config_was_not_rendered(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        _wire(app, tmp_path)
        (tmp_path / "app-config").write_text("", encoding="utf-8")
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")

        created = _create(client, admin_headers, listeners=["grpc"]).json()
        deleted = _delete(client, admin_headers).json()
        opened = client.post(f"{LISTENERS}/grpc/open", headers=admin_headers).json()
        updated = _disable(client, admin_headers).json()

        for answer in (created, deleted, opened, updated):
            assert appconfig.NOT_RENDERED in answer["apps_sync_error"]


class TestTheReceiverFollows:
    """A credential write brings the receiver's overlay into step, as a source write does."""

    def test_a_new_credential_s_binding_reaches_the_receiver_as_tenant_ids(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)

        resp = _create(client, admin_headers, orgs=["acme", "beta"], default_org="beta")

        assert resp.status_code == 201, resp.text
        assert resp.json()["apps_synced"] == ["dfe-receiver/main: sync routing"]
        overlay = gc.get("helmvars", RECEIVER_OVERLAY)["config"]
        assert overlay["ingest_bindings"] == {
            "credentials": {
                "agents": {"orgs": ["acme-prod", "acme-dev", "beta"], "default_org": "beta"}
            }
        }
        assert overlay["routing"]["default_org_id"] == "unassigned"

    def test_a_deleted_credential_leaves_the_receiver(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)
        created = _create(client, admin_headers)

        client.delete(
            f"{BASE}/agents", headers={**admin_headers, "If-Match": created.headers["ETag"]}
        )

        assert gc.get("helmvars", RECEIVER_OVERLAY)["config"]["ingest_bindings"] == {
            "credentials": {}
        }

    def test_disabling_a_bound_org_takes_it_out_of_the_receiver_s_binding(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _create(client, admin_headers, orgs=["acme", "beta"], default_org="beta")

        resp = client.put("/api/v1/orgs/beta", json={"enabled": False}, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        bound = gc.get("helmvars", RECEIVER_OVERLAY)["config"]["ingest_bindings"]
        assert bound == {
            "credentials": {
                "agents": {"orgs": ["acme-prod", "acme-dev"], "default_org": "acme-prod"}
            }
        }

    def test_an_org_s_new_tenant_id_reaches_the_binding(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _create(client, admin_headers)

        resp = client.put("/api/v1/orgs/acme", json={"org_ids": ["acme-eu"]}, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        bound = gc.get("helmvars", RECEIVER_OVERLAY)["config"]["ingest_bindings"]
        assert bound == {"credentials": {"agents": {"orgs": ["acme-eu"], "default_org": "acme-eu"}}}


LISTENERS = "/api/v1/ingest/listeners"


def _delete(client, headers, name="agents", etag="", query=""):
    etag = etag or client.get(f"{BASE}/{name}", headers=headers).headers["ETag"]
    return client.delete(f"{BASE}/{name}{query}", headers={**headers, "If-Match": etag})


def _close(client, headers, *names: str) -> None:
    for name in names or BEARER_LISTENERS:
        resp = client.post(f"{LISTENERS}/{name}/close", headers=headers)
        assert resp.status_code == 200, resp.text


def _listeners(client, headers) -> dict[str, tuple[bool, int]]:
    """Each listener's ``(token_required, credential_count)``."""
    resp = client.get(LISTENERS, headers=headers)
    assert resp.status_code == 200, resp.text
    return {
        item["name"]: (item["token_required"], item["credential_count"])
        for item in resp.json()["items"]
    }


def _out_of_step(client, headers) -> list[str]:
    """The listeners the list says the receiver's config does not match."""
    resp = client.get(LISTENERS, headers=headers)
    assert resp.status_code == 200, resp.text
    return [item["name"] for item in resp.json()["items"] if not item["receiver_in_step"]]


def _opened(doc: dict) -> None:
    doc["config"]["server"]["auth"] = {"mode": "none"}


def _other_source(doc: dict) -> None:
    doc["config"]["server"]["auth"]["bearer"]["secret_source"] = "file:/elsewhere"


def _no_source(doc: dict) -> None:
    del doc["config"]["server"]["auth"]["bearer"]


def _no_block(doc: dict) -> None:
    del doc["config"]["server"]["auth"]


def _overridden(doc: dict) -> None:
    doc["configOverrides"] = {"server": {"auth": {"mode": "none"}}}


def _render_open(config: Path) -> None:
    doc = yaml_load_string(config.read_text(encoding="utf-8"))
    doc["server"]["auth"] = {"mode": "none"}
    config.write_text(json.dumps(doc), encoding="utf-8")


def _render_broken(config: Path) -> None:
    config.write_text("server: [\n", encoding="utf-8")


def _mode(gc: GitCrud, section: str) -> str:
    return gc.get("helmvars", RECEIVER_OVERLAY)["config"][section]["auth"]["mode"]


def _edit_off(client, headers):
    etag = client.get(f"{BASE}/agents", headers=headers).headers["ETag"]
    return client.put(
        f"{BASE}/agents", json={"listeners": ["grpc"]}, headers={**headers, "If-Match": etag}
    )


def _disable(client, headers):
    return client.put("/api/v1/orgs/acme", json={"enabled": False}, headers=headers)


def _delete_org(client, headers):
    return client.delete("/api/v1/orgs/acme", headers=headers)


def _drop_http(client, headers):
    etag = client.get(f"{BASE}/agents", headers=headers).headers["ETag"]
    return client.put(
        f"{BASE}/agents", json={"listeners": ["grpc"]}, headers={**headers, "If-Match": etag}
    )


REVOCATIONS = pytest.mark.parametrize(
    "revoke",
    [_disable, _delete_org, _drop_http],
    ids=["org-disabled", "org-deleted", "listener-dropped"],
)


def _raising(failure: Exception):
    def fail(*_args, **_kwargs):
        raise failure

    return fail


def _held() -> GitopsUnavailableError:
    held = GitopsUnavailableError("the gitops clone holds a write not yet undone")
    held.unrecovered = True
    held.retry_after_seconds = 7
    return held


REFUSALS = pytest.mark.parametrize(
    ("failure", "said", "retry_after"),
    [
        (GitopsUnavailableError("forge down"), "unreachable", "1"),
        (_held(), "hasn't finished undoing an earlier change", "7"),
        (GitopsRefusedError("the remote refused the push"), "refused the write", None),
        (GitopsRemoteError("unexpected http resp 401"), "a retry will not fix it", None),
    ],
    ids=["forge-down", "held", "push-refused", "credential-rejected"],
)

UNREADABLE = "fix governance/settings/ingest_listeners.yaml"
UNREACHABLE = "deploy repo is unreachable"
CANNOT_REACH = "can't reach the git server"
NO_RETRY = "a retry will not fix it"
NOT_DELETED = (
    "The org was not deleted, but its accounts, keys, providers and hunts were already changed."
)
NOT_DISABLED = "The org was not disabled, but any hunt naming it was already updated."

DAMAGE = pytest.mark.parametrize(
    "damage",
    [
        b"token_required: http\n",
        b"token_required: 2026-13-45\n",
        b"token_required: !!int abc\n",
        b"token_required: [\xff\xfe]\n",
        None,
        0o000,
    ],
    ids=["not-a-list", "bad-date", "bad-int", "not-utf-8", "a-directory", "no-permission"],
)
WHERE = pytest.mark.parametrize("where", ["config-dir", "deploy-repo"])


def _damage(app, tmp_path, where: str, damage: bytes | int | None) -> None:
    """Put *damage* where the list is kept: its bytes, a mode, or ``None`` for a directory."""
    root = Path(app.state.settings.config_dir) if where == "config-dir" else tmp_path / "deploy"
    doc = root / LISTENERS_FILE
    doc.parent.mkdir(exist_ok=True, parents=True)
    doc.unlink(missing_ok=True)
    if damage is None:
        doc.mkdir()
    elif isinstance(damage, int):
        doc.write_bytes(b"token_required: [http]\n")
        doc.chmod(damage)
        if os.access(doc, os.R_OK):
            pytest.skip("this user reads past the mode")
    else:
        doc.write_bytes(damage)


def _rotate(client, headers):
    return client.post(f"{BASE}/agents/rotate", headers=headers)


def _edit_keeping(client, headers):
    etag = client.get(f"{BASE}/agents", headers=headers).headers["ETag"]
    return client.put(
        f"{BASE}/agents",
        json={"listeners": ["http"], "orgs": ["acme", "beta"]},
        headers={**headers, "If-Match": etag},
    )


def _detach(patched, app, tmp_path) -> None:
    """Point the list at a deploy repo whose clone has not landed, as after a failed start."""
    repo = GitopsRepo(
        local_path=str(tmp_path / "uncloned"), repo_url=str(tmp_path / "missing.git"), push=False
    )
    store = TokenListenerStore(
        config_dir=Path(app.state.settings.config_dir), crud=GitCrud(repo, wait_for_clone=True)
    )
    patched.setattr(app.state.org_registry, "token_listeners", store)


def _lands_during_the_list_write(monkeypatch, app, write: Callable[[], None]) -> None:
    """Make *write* land while this engine waits on the closed list, as another replica's would."""
    store = app.state.org_registry.token_listeners
    real = store.require

    def waiting(*args, **kwargs):
        monkeypatch.setattr(store, "require", real)
        done = real(*args, **kwargs)
        write()
        return done

    monkeypatch.setattr(store, "require", waiting)


def _hunt(client, headers, org="acme") -> None:
    body = {
        "name": "h1",
        "cron": "*/5 * * * *",
        "rules": ["certutil"],
        "global_source_table_name": "dfe.main",
        "global_target_table_name": "dfe.detection",
        "customers": [org],
    }
    resp = client.post("/api/v1/hunts", json=body, headers=headers)
    assert resp.status_code == 201, resp.text


def _cut_after_the_hunts(
    monkeypatch, app, cut: Callable[[], object], *, adding: IngestListener | None = None
) -> None:
    """Run *cut* once the hunts are written, another replica first adding *adding*."""
    real = orgs_api.store_hunt_tenant_ids

    def then_cut(*args, **kwargs):
        monkeypatch.setattr(orgs_api, "store_hunt_tenant_ids", real)
        outcome = real(*args, **kwargs)
        if adding:
            peer = OrgRegistry(Path(app.state.settings.config_dir) / "orgs")
            peer.ingest_credentials.put(
                IngestCredential(
                    name="late",
                    org="acme",
                    orgs=["acme"],
                    default_org="acme",
                    listeners=[adding],
                ),
                new=True,
            )
        cut()
        return outcome

    monkeypatch.setattr(orgs_api, "store_hunt_tenant_ids", then_cut)


def _disable_with_new_ids(client, headers):
    return client.put(
        "/api/v1/orgs/acme", json={"enabled": False, "org_ids": ["acme-new"]}, headers=headers
    )


class TestAListenerStaysClosed:
    """Closed after its last credential goes, and open again only when an operator says."""

    @REFUSALS
    @pytest.mark.parametrize(
        "revoke",
        [_delete, _edit_off, _disable, _delete_org],
        ids=["delete", "edit-off", "org-disabled", "org-deleted"],
    )
    def test_a_revocation_the_list_cannot_record_is_503_and_changes_nothing(
        self,
        client,
        app,
        admin_headers,
        orgs,
        tmp_path,
        monkeypatch,
        revoke,
        failure,
        said,
        retry_after,
    ):
        gc = _wire(app, tmp_path)
        token = _create(client, admin_headers, listeners=["http"]).json()["token"]
        gc.delete("gov_settings", "ingest_listeners", "test")

        with monkeypatch.context() as patched:
            patched.setattr(gc, "put", _raising(failure))
            refused = revoke(client, admin_headers)

        assert refused.status_code == 503, refused.text
        assert refused.json()["code"] == "service_unavailable"
        assert "stays live" in refused.json()["detail"]
        assert said in refused.json()["detail"]
        assert refused.headers.get("Retry-After") == retry_after
        held = client.get(f"{BASE}/agents", headers=admin_headers).json()
        assert held["listeners"] == ["http"]
        assert client.get("/api/v1/orgs/acme", headers=admin_headers).json()["enabled"] is True
        assert _bearer(app, "http") == f"agents:{token}\n"

        retried = revoke(client, admin_headers)

        assert retried.is_success, retried.text
        assert _mode(gc, "server") == "bearer"

    def test_a_push_that_never_landed_does_not_count_as_stored(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch
    ):
        bare, branch = seeded_remote(tmp_path)
        gc = _wire(app, tmp_path, remote=(bare, branch))
        _create(client, admin_headers, listeners=["http"])
        gc.delete("gov_settings", "ingest_listeners", "test")
        # A commit the remote never took, on a clone that now cannot reach the remote.
        doc = Path(gc.repo_path) / "governance" / "settings" / "ingest_listeners.yaml"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("token_required:\n- http\n", encoding="utf-8")
        porcelain.add(str(gc.repo_path), paths=[str(doc)])
        porcelain.commit(
            str(gc.repo_path), message=b"unpushed", author=b"t <t@t>", committer=b"t <t@t>"
        )
        away = bare.rename(tmp_path / "away.git")

        refused = _delete(client, admin_headers)

        assert refused.status_code == 503, refused.text
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 200

        away.rename(bare)
        deleted = _delete(client, admin_headers)

        assert deleted.status_code == 200, deleted.text
        assert gc.get_remote("gov_settings", "ingest_listeners") == {"token_required": ["http"]}

    def test_with_no_clone_yet_the_list_is_not_kept_anywhere_else(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch
    ):
        gc = _wire(app, tmp_path)
        _create(client, admin_headers, listeners=["http"])
        gc.delete("gov_settings", "ingest_listeners", "test")
        with monkeypatch.context() as patched:
            _detach(patched, app, tmp_path)

            deleted = _delete(client, admin_headers)
            created = _create(client, admin_headers, name="spare", listeners=["grpc"])
            opened = client.post(f"{LISTENERS}/grpc/open", headers=admin_headers)
            listed = client.get(LISTENERS, headers=admin_headers).json()["items"]

        for resp in (deleted, created, opened):
            assert resp.status_code == 503, resp.text
            assert "Retry-After" in resp.headers
        assert all(UNREACHABLE in resp.json()["detail"] for resp in (deleted, created))
        assert CANNOT_REACH in opened.json()["detail"]
        assert all(item["token_required"] for item in listed)
        assert all(CANNOT_REACH in item["closed_reason"] for item in listed)
        assert not (Path(app.state.settings.config_dir) / LISTENERS_FILE).exists()
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 200

    @REFUSALS
    def test_a_create_the_list_cannot_record_is_503_and_stores_nothing(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch, failure, said, retry_after
    ):
        gc = _wire(app, tmp_path)
        monkeypatch.setattr(gc, "put", _raising(failure))

        resp = _create(client, admin_headers, listeners=["http"])

        assert resp.status_code == 503, resp.text
        assert resp.json()["code"] == "service_unavailable"
        assert said in resp.json()["detail"]
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
        assert _stored_tokens(app, "agents") == []

    def test_a_record_the_disk_refuses_closes_nothing(
        self, client, app, admin_headers, orgs, monkeypatch
    ):
        _disk_is_full(monkeypatch)

        resp = _create(client, admin_headers, listeners=["http"])

        assert resp.status_code == 500, resp.text
        assert app.state.org_registry.token_listeners.get() == frozenset()
        assert _stored_tokens(app, "agents") == []

    def test_a_failed_create_leaves_closed_what_another_write_relies_on(
        self, client, app, admin_headers, orgs, monkeypatch
    ):
        registry = app.state.org_registry
        other = IngestCredential(
            name="spare", org="acme", orgs=["acme"], default_org="acme", listeners=["http"]
        )

        def beaten(*_args, **_kwargs):
            # Another replica creates and deletes a credential on the listener mid-create.
            registry.ingest_credentials.put(other, new=True)
            registry.ingest_credentials.delete("spare", current=other)
            raise SecretsError("refused")

        monkeypatch.setattr(credentials_api, "sync_bearer_tokens", beaten)

        resp = _create(client, admin_headers, listeners=["http"])

        assert resp.status_code == 503, resp.text
        assert registry.token_listeners.get() == {"http"}
        assert "stays closed" in resp.json()["detail"]
        assert "/api/v1/ingest/listeners/http/open" in resp.json()["detail"]

    @pytest.mark.parametrize("broken", ["no-clone", "unreadable", "forge-down"])
    @pytest.mark.parametrize("write", [_rotate, _edit_keeping], ids=["rotate", "edit-keeping"])
    def test_a_write_that_adds_no_listener_never_needs_the_list(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch, write, broken
    ):
        bare, branch = seeded_remote(tmp_path)
        gc = _wire(app, tmp_path, remote=(bare, branch))
        _create(client, admin_headers, listeners=["http"])
        gc.delete("gov_settings", "ingest_listeners", "test")
        with monkeypatch.context() as patched:
            if broken == "no-clone":
                _detach(patched, app, tmp_path)
            elif broken == "unreadable":
                patched.setattr(gc, "get", lambda **_kwargs: {"token_requird": ["http"]})
            else:
                bare.rename(tmp_path / "away.git")

            resp = write(client, admin_headers)

        assert resp.status_code == 200, resp.text

    @DAMAGE
    @WHERE
    def test_a_delete_with_the_list_unreadable_says_to_fix_it(
        self, client, app, admin_headers, orgs, tmp_path, where, damage
    ):
        if where == "deploy-repo":
            _wire(app, tmp_path)
        _create(client, admin_headers, listeners=["http"])
        _damage(app, tmp_path, where, damage)

        deleted = _delete(client, admin_headers)
        listed = client.get(LISTENERS, headers=admin_headers).json()["items"]

        assert deleted.status_code == 503, deleted.text
        assert UNREADABLE in deleted.json()["detail"]
        assert "again" not in deleted.json()["detail"]
        assert "Retry-After" not in deleted.headers
        assert all(item["token_required"] for item in listed)
        assert all(UNREADABLE in item["closed_reason"] for item in listed)

    @pytest.mark.parametrize(
        ("read", "said"),
        [
            (lambda _rel: "token_required: 2026-13-45\n", UNREADABLE),
            (_raising(GitopsRemoteError("unexpected http resp 401")), NO_RETRY),
        ],
        ids=["cannot-be-loaded", "credential-rejected"],
    )
    def test_a_delete_the_remote_list_stops_is_not_told_to_retry(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch, read, said
    ):
        gc = _wire(app, tmp_path, remote=seeded_remote(tmp_path))
        _create(client, admin_headers, listeners=["http"])
        monkeypatch.setattr(gc.repo, "read_remote_file", read)

        deleted = _delete(client, admin_headers)

        assert deleted.status_code == 503, deleted.text
        assert said in deleted.json()["detail"]
        assert "again" not in deleted.json()["detail"]
        assert "Retry-After" not in deleted.headers

    def test_a_readable_list_gives_no_reason(self, client, admin_headers, orgs):
        _create(client, admin_headers, listeners=["http"])

        listed = client.get(LISTENERS, headers=admin_headers).json()["items"]

        assert [item["closed_reason"] for item in listed] == [None] * len(listed)

    @pytest.mark.parametrize(
        ("revoke", "gone"),
        [(_delete_org, 204), (_disable_with_new_ids, 200)],
        ids=["org-deleted", "org-disabled"],
    )
    def test_a_cascade_asks_the_list_again_only_for_what_was_added(
        self,
        client,
        app,
        admin_headers,
        orgs,
        tmp_path,
        monkeypatch,
        certutil_rule,
        revoke,
        gone,
    ):
        bare, branch = seeded_remote(tmp_path)
        _wire(app, tmp_path, remote=(bare, branch))
        _hunt(client, admin_headers)
        _create(client, admin_headers, listeners=["http"])
        _cut_after_the_hunts(monkeypatch, app, lambda: bare.rename(tmp_path / "away.git"))

        resp = revoke(client, admin_headers)

        assert resp.status_code == gone, resp.text

    @pytest.mark.parametrize(
        ("revoke", "changed", "again"),
        [
            (_delete_org, NOT_DELETED, "Send the delete again."),
            (_disable_with_new_ids, NOT_DISABLED, "Send the request again."),
        ],
        ids=["org-deleted", "org-disabled"],
    )
    @pytest.mark.parametrize(
        ("failure", "retries"),
        [
            (GitopsUnavailableError("forge down"), True),
            (GitopsRemoteError("unexpected http resp 401"), False),
        ],
        ids=["forge-down", "credential-rejected"],
    )
    def test_a_cascade_stopped_after_its_first_check_says_what_changed(
        self,
        client,
        app,
        admin_headers,
        orgs,
        tmp_path,
        monkeypatch,
        revoke,
        changed,
        again,
        failure,
        retries,
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers, listeners=["http"])
        store = app.state.org_registry.token_listeners
        _cut_after_the_hunts(
            monkeypatch,
            app,
            lambda: monkeypatch.setattr(store, "require", _raising(failure)),
            adding="grpc",
        )

        resp = revoke(client, admin_headers)

        assert resp.status_code == 503, resp.text
        detail = resp.json()["detail"]
        assert detail.startswith(f"{changed} {again}" if retries else changed)
        assert (again in detail) is retries
        assert ("Retry-After" in resp.headers) is retries
        assert "Nothing was changed" not in detail
        assert client.get("/api/v1/orgs/acme", headers=admin_headers).json()["enabled"] is True

    def test_a_disable_is_409_when_the_org_s_ids_move_while_the_list_is_confirmed(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        _create(client, admin_headers, listeners=["http"])
        moved = ["acme-prod", "acme-dev", "acme-peer"]

        def peer_edits() -> None:
            replica_b.put("/api/v1/orgs/acme", json={"org_ids": moved}, headers=admin_headers)

        _lands_during_the_list_write(monkeypatch, app, peer_edits)

        resp = _disable(client, admin_headers)

        assert resp.status_code == 409, resp.text
        org = client.get("/api/v1/orgs/acme", headers=admin_headers).json()
        assert (org["enabled"], org["org_ids"]) == (True, moved)

    def test_deleting_a_disabled_org_s_credential_leaves_an_opened_listener_open(
        self, client, app, admin_headers, orgs
    ):
        _create(client, admin_headers, listeners=["http"])
        _disable(client, admin_headers)
        assert client.post(f"{LISTENERS}/http/open", headers=admin_headers).status_code == 200

        assert _delete(client, admin_headers).status_code == 200
        assert app.state.org_registry.token_listeners.get() == frozenset()

    def test_the_last_delete_says_so_and_the_receiver_keeps_asking_for_a_token(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)
        created = _create(client, admin_headers, listeners=["otlp", "http"])

        previewed = _delete(client, admin_headers, query="?dry_run=true")
        deleted = _delete(client, admin_headers, etag=created.headers["ETag"])

        assert previewed.json()["closed_listeners"] == ["http", "otlp"]
        assert deleted.json()["closed_listeners"] == ["http", "otlp"]
        assert deleted.json()["apps_sync_error"] is None
        assert (_mode(gc, "server"), _mode(gc, "otlp"), _mode(gc, "grpc")) == (
            "bearer",
            "bearer",
            "none",
        )
        assert _bearer(app, "http") == "\n"
        assert gc.get("gov_settings", "ingest_listeners") == {"token_required": ["http", "otlp"]}

    def test_a_listener_another_credential_lists_is_not_named(self, client, admin_headers, orgs):
        _create(client, admin_headers, listeners=["http", "otlp"])
        _create(client, admin_headers, name="spare", listeners=["http"])

        assert _delete(client, admin_headers).json()["closed_listeners"] == ["otlp"]

    def test_the_list_says_which_need_a_token_and_how_many_credentials_hold_one(
        self, client, admin_headers, orgs
    ):
        _create(client, admin_headers, listeners=["http", "otlp"])
        _create(client, admin_headers, name="spare", listeners=["http"])
        _delete(client, admin_headers)

        assert _listeners(client, admin_headers) == {
            "http": (True, 1),
            "grpc": (False, 0),
            "otlp": (True, 0),
            "splunk_hec": (False, 0),
            "prometheus_rw": (False, 0),
        }

    def test_an_operator_opens_it(self, client, app, admin_headers, orgs, tmp_path):
        gc = _wire(app, tmp_path)
        _create(client, admin_headers, listeners=["http"])
        _delete(client, admin_headers)

        previewed = client.post(f"{LISTENERS}/http/open?dry_run=true", headers=admin_headers)

        assert previewed.status_code == 200, previewed.text
        assert (previewed.json()["token_required"], previewed.json()["dry_run"]) == (False, True)
        assert _mode(gc, "server") == "bearer"

        opened = client.post(f"{LISTENERS}/http/open", headers=admin_headers)

        assert opened.status_code == 200, opened.text
        body = opened.json()
        assert (body["name"], body["token_required"], body["dry_run"]) == ("http", False, False)
        assert body["apps_synced"] == ["dfe-receiver/main: sync routing"]
        assert _mode(gc, "server") == "none"
        assert gc.get("gov_settings", "ingest_listeners") == {"token_required": []}

    @pytest.mark.parametrize("query", ["", "?dry_run=true"])
    def test_it_cannot_be_opened_while_a_credential_lists_it(
        self, client, admin_headers, orgs, query
    ):
        _create(client, admin_headers, listeners=["http"])

        resp = client.post(f"{LISTENERS}/http/open{query}", headers=admin_headers)

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "listener_in_use"
        assert "is covered by ingest credential 'agents' of org 'acme'" in resp.json()["detail"]
        assert _listeners(client, admin_headers)["http"] == (True, 1)

    def test_the_list_names_the_credentials_that_cover_each_listener(
        self, client, admin_headers, orgs
    ):
        _create(client, admin_headers, listeners=["http", "otlp"])

        listed = client.get(LISTENERS, headers=admin_headers).json()["items"]
        covering = {item["name"]: item["credentials"] for item in listed}

        held = {"org": "acme", "name": "agents", "listeners": ["http", "otlp"]}
        expected = {name: [] for name in BEARER_LISTENERS} | {"http": [held], "otlp": [held]}
        assert covering == expected

    @pytest.mark.parametrize(
        ("failure", "status", "said", "retry_after"),
        [
            (GitopsUnavailableError("forge down"), 503, "can't reach the git server", "1"),
            (_held(), 503, "hasn't finished undoing an earlier change to its settings", "7"),
            (GitopsRefusedError("protected branch"), 503, "refused the engine's change", None),
            (GitopsRemoteError("http resp 401"), 503, "can't use the git server", None),
            (OSError("no space left"), 503, "couldn't write to its settings", None),
            (
                ConcurrencyConflictError("gov_settings", "ingest_listeners", {}, "abc"),
                409,
                "Someone else saved a change",
                None,
            ),
        ],
        ids=["forge-down", "held", "push-refused", "credential-rejected", "disk", "conflict"],
    )
    def test_a_close_that_is_not_saved_says_why_in_plain_words(
        self,
        client,
        app,
        admin_headers,
        orgs,
        tmp_path,
        monkeypatch,
        failure,
        status,
        said,
        retry_after,
    ):
        gc = _wire(app, tmp_path)
        monkeypatch.setattr(gc, "put", _raising(failure))

        resp = client.post(f"{LISTENERS}/http/close", headers=admin_headers)

        assert resp.status_code == status, resp.text
        assert said in resp.json()["detail"]
        assert str(failure) not in resp.json()["detail"]
        assert "deploy" not in resp.json()["detail"]
        assert resp.headers.get("Retry-After") == retry_after

    @pytest.mark.parametrize(
        ("change", "before", "mode"), [("close", "open", "bearer"), ("open", "close", "none")]
    )
    def test_a_write_the_receiver_missed_is_listed_until_it_is_sent_again(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch, change, before, mode
    ):
        gc = _wire(app, tmp_path)
        client.post(f"{LISTENERS}/http/{before}", headers=admin_headers)
        assert _out_of_step(client, admin_headers) == []

        with monkeypatch.context() as patched:
            patched.setattr(sources_api.derived, "plan", _raising(RuntimeError("repo locked")))
            first = client.post(f"{LISTENERS}/http/{change}", headers=admin_headers).json()

        assert first["apps_sync_error"]
        assert first["receiver_in_step"] is False
        assert _out_of_step(client, admin_headers) == ["http"]

        again = client.post(f"{LISTENERS}/http/{change}", headers=admin_headers).json()

        assert again["apps_sync_error"] is None
        assert again["receiver_in_step"] is True
        assert _mode(gc, "server") == mode
        assert _out_of_step(client, admin_headers) == []

    @pytest.mark.parametrize(
        ("target", "command"),
        [("docker", "make apply SERVICES=dfe-receiver"), ("kubernetes", None)],
    )
    def test_the_list_and_a_write_name_the_command_that_restarts_the_receiver(
        self, client, app, admin_headers, orgs, target, command
    ):
        app.state.settings.deployment.target = target

        listed = client.get(LISTENERS, headers=admin_headers).json()["items"]
        url = f"{LISTENERS}/http/close"
        previewed = client.post(f"{url}?dry_run=true", headers=admin_headers).json()
        written = client.post(url, headers=admin_headers).json()

        assert previewed["receiver_in_step"] is None
        assert {item["restart_command"] for item in listed} == {command}
        assert previewed["restart_command"] == command
        assert written["restart_command"] == command

    def test_a_receiver_config_that_cannot_be_read_is_not_said_to_agree(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch
    ):
        _wire(app, tmp_path)
        monkeypatch.setattr(ingest_api.instances, "read_overlay", _raising(OSError("gone")))

        assert _out_of_step(client, admin_headers) == list(BEARER_LISTENERS)

    @pytest.mark.parametrize("edit", [_opened, _other_source, _no_source, _no_block, _overridden])
    def test_a_closed_listener_agrees_only_with_its_own_auth_block(
        self, client, app, admin_headers, orgs, tmp_path, edit
    ):
        gc = _wire(app, tmp_path)
        _close(client, admin_headers, "http")
        assert _out_of_step(client, admin_headers) == []

        doc = gc.get("helmvars", RECEIVER_OVERLAY)
        edit(doc)
        gc.put("helmvars", RECEIVER_OVERLAY, doc, "test", message="test: hand edit")

        assert _out_of_step(client, admin_headers) == ["http"]

    def test_with_no_receiver_overlay_nothing_is_said_to_agree(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)
        gc.delete("helmvars", RECEIVER_OVERLAY, "test")

        assert _out_of_step(client, admin_headers) == list(BEARER_LISTENERS)

    @pytest.mark.parametrize(
        ("edit", "missed"),
        [
            (_render_open, ["http"]),
            (_render_broken, list(BEARER_LISTENERS)),
            (Path.unlink, list(BEARER_LISTENERS)),
        ],
        ids=["stale", "unloadable", "missing"],
    )
    def test_on_compose_the_rendered_file_has_to_agree_too(
        self, client, app, admin_headers, orgs, tmp_path, otel, edit, missed
    ):
        _compose(app, tmp_path)
        _close(client, admin_headers, "http")
        assert _out_of_step(client, admin_headers) == []

        edit(tmp_path / "app-config" / "dfe-receiver" / "config.yaml")

        assert _out_of_step(client, admin_headers) == missed

    def test_on_compose_with_nowhere_to_render_nothing_is_said_to_agree(
        self, client, app, admin_headers, orgs, tmp_path, otel
    ):
        _compose(app, tmp_path)
        _close(client, admin_headers, "http")
        app.state.settings.deployment.app_config_dir = ""

        assert _out_of_step(client, admin_headers) == list(BEARER_LISTENERS)

    def test_an_unreadable_list_is_not_said_to_agree(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        _wire(app, tmp_path)
        _close(client, admin_headers, "http")
        _damage(app, tmp_path, "deploy-repo", b"token_required: http\n")

        assert _out_of_step(client, admin_headers) == list(BEARER_LISTENERS)

    def test_with_no_deploy_repo_nothing_is_said_to_agree(self, client, admin_headers, orgs):
        _create(client, admin_headers, listeners=["http"])

        assert _out_of_step(client, admin_headers) == list(BEARER_LISTENERS)

    def test_a_scoped_caller_is_told_only_its_own_orgs_credential_names(
        self, client, app, api_settings, admin_headers, orgs
    ):
        _create(client, admin_headers, listeners=["http"])
        theirs = client.put(
            "/api/v1/orgs/beta/ingest-credentials/beta-agents",
            json={"listeners": ["http"]},
            headers={**admin_headers, **CREATE},
        )
        assert theirs.status_code == 201, theirs.text
        tenant = _reads_acme_alone(app, api_settings)
        url = f"{LISTENERS}/http"

        listed = tenant.get(LISTENERS)
        previewed = tenant.post(f"{url}/close?dry_run=true")
        refused = tenant.post(f"{url}/open")
        written = tenant.post(f"{url}/close")

        http = next(i for i in listed.json()["items"] if i["name"] == "http")
        for answer in (http, previewed.json(), written.json()):
            assert answer["credential_count"] == 2
            assert [held["name"] for held in answer["credentials"]] == ["agents"]
        assert refused.status_code == 409, refused.text
        assert "'agents' of org 'acme', 1 you can't read" in refused.text
        for resp in (listed, previewed, refused, written):
            assert "beta" not in resp.text

    @pytest.mark.parametrize(
        "damage",
        [
            b"token_required: [sk-in-the-list]\n",
            b"sk-in-the-list\n",
            b"token_required: {sk-in-the-list\n",
        ],
        ids=["not-a-listener", "not-a-mapping", "not-yaml"],
    )
    @pytest.mark.parametrize("query", ["", "?dry_run=true"])
    def test_a_refused_write_shows_nothing_of_the_damaged_list(
        self, client, app, admin_headers, orgs, tmp_path, damage, query
    ):
        _damage(app, tmp_path, "config-dir", damage)

        resp = client.post(f"{LISTENERS}/http/close{query}", headers=admin_headers)

        assert resp.status_code == 409, resp.text
        assert "ingest_listeners.yaml: it" in resp.json()["detail"]
        assert "sk-in-the-list" not in resp.text

    def test_a_credential_file_that_cannot_be_read_is_not_a_failed_write(
        self, client, app, admin_headers, orgs, monkeypatch
    ):
        credentials = app.state.org_registry.ingest_credentials
        monkeypatch.setattr(credentials, "list", _raising(OSError("/srv/held")))

        resp = client.post(f"{LISTENERS}/http/close", headers=admin_headers)

        assert resp.status_code == 503, resp.text
        assert "couldn't read its organisations" in resp.json()["detail"]
        assert "/srv/held" not in resp.text

    def test_disabling_the_org_keeps_it_closed_and_lets_it_be_opened(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _create(client, admin_headers, listeners=["http"])

        client.put("/api/v1/orgs/acme", json={"enabled": False}, headers=admin_headers)

        assert _mode(gc, "server") == "bearer"
        assert _listeners(client, admin_headers)["http"] == (True, 0)
        assert client.post(f"{LISTENERS}/http/open", headers=admin_headers).status_code == 200
        assert _mode(gc, "server") == "none"

    @DAMAGE
    @WHERE
    def test_an_unreadable_list_refuses_a_create_and_an_open(
        self, client, app, admin_headers, orgs, tmp_path, where, damage
    ):
        if where == "deploy-repo":
            _wire(app, tmp_path)
        _damage(app, tmp_path, where, damage)

        created = _create(client, admin_headers)
        listed = client.get(LISTENERS, headers=admin_headers).json()["items"]
        previewed = client.post(f"{LISTENERS}/http/open?dry_run=true", headers=admin_headers)
        opened = client.post(f"{LISTENERS}/http/open", headers=admin_headers)
        shut = client.post(f"{LISTENERS}/http/close", headers=admin_headers)

        for resp in (created, previewed, opened, shut):
            assert resp.status_code == 409, resp.text
            assert resp.json()["code"] == "ingest_listeners_unreadable"
        assert all(UNREADABLE in item["closed_reason"] for item in listed)
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
        assert _stored_tokens(app, "agents") == []

    def test_an_unknown_listener_is_422(self, client, admin_headers):
        resp = client.post(f"{LISTENERS}/syslog/open", headers=admin_headers)

        assert resp.status_code == 422

    def test_a_viewer_cannot_open_one(self, client, viewer_headers, orgs):
        resp = client.post(f"{LISTENERS}/http/open", headers=viewer_headers)

        assert resp.status_code == 403

    def test_an_org_s_admin_cannot_open_a_deployment_s_listener(self, client, acme_admin):
        resp = client.post(f"{LISTENERS}/http/open", headers=acme_admin)

        assert resp.status_code == 403


class TestClosingAListener:
    """Every org's senders share a listener, so only a caller at system scope closes one."""

    @pytest.mark.parametrize("query", ["", "?dry_run=true"])
    def test_an_org_admin_s_create_leaves_an_open_one_open(
        self, client, app, admin_headers, acme_admin, query
    ):
        _close(client, admin_headers, "grpc")

        resp = client.put(
            f"{BASE}/agents{query}",
            json={"listeners": ["grpc", "http"]},
            headers={**acme_admin, **CREATE},
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "listener_open"
        assert f"{LISTENERS}/http/close" in resp.json()["detail"]
        assert "grpc/close" not in resp.json()["detail"]
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
        assert _stored_tokens(app, "agents") == []
        assert _listeners(client, admin_headers)["http"] == (False, 0)

    def test_an_org_admin_s_edit_cannot_add_an_open_one(self, client, admin_headers, acme_admin):
        _close(client, admin_headers, "grpc")
        created = _create(client, acme_admin, listeners=["grpc"])
        assert created.status_code == 201, created.text

        added = client.put(
            f"{BASE}/agents",
            json={"listeners": ["grpc", "http"]},
            headers={**acme_admin, "If-Match": created.headers["ETag"]},
        )
        kept = client.put(
            f"{BASE}/agents",
            json={"listeners": ["grpc"]},
            headers={**acme_admin, "If-Match": created.headers["ETag"]},
        )

        assert added.status_code == 409, added.text
        assert added.json()["code"] == "listener_open"
        assert kept.status_code == 200, kept.text
        assert _listeners(client, admin_headers)["http"] == (False, 0)

    def test_an_org_admin_adds_one_after_the_close(self, client, admin_headers, acme_admin):
        _close(client, admin_headers, "http")

        resp = _create(client, acme_admin, listeners=["http"])

        assert resp.status_code == 201, resp.text
        assert _listeners(client, admin_headers)["http"] == (True, 1)

    def test_a_close_reaches_the_receiver_and_an_open_undoes_it(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        gc = _wire(app, tmp_path)

        previewed = client.post(f"{LISTENERS}/http/close?dry_run=true", headers=admin_headers)
        before = _listeners(client, admin_headers)["http"]
        closed = client.post(f"{LISTENERS}/http/close", headers=admin_headers)
        again = client.post(f"{LISTENERS}/http/close", headers=admin_headers)

        assert previewed.json()["dry_run"] is True
        assert previewed.json()["token_required"] is True
        assert before == (False, 0)
        assert closed.json()["token_required"] is True, closed.text
        assert closed.json()["apps_synced"]
        assert again.status_code == 200, again.text
        assert _mode(gc, "server") == "bearer"
        assert client.post(f"{LISTENERS}/http/open", headers=admin_headers).status_code == 200
        assert _mode(gc, "server") == "none"

    def test_one_a_credential_lists_stays_closed(self, client, admin_headers, orgs):
        _create(client, admin_headers, listeners=["http"])

        resp = client.post(f"{LISTENERS}/http/close", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["credential_count"] == 1

    @pytest.mark.parametrize("who", ["viewer_headers", "acme_admin"])
    def test_only_a_caller_at_system_scope_closes_one(self, client, request, admin_headers, who):
        headers = request.getfixturevalue(who)

        resp = client.post(f"{LISTENERS}/http/close", headers=headers)

        assert resp.status_code == 403, resp.text
        assert _listeners(client, admin_headers)["http"] == (False, 0)


class _Otel:
    """The otel tables as the receiver that started at ``started`` fills them, None for a failed read."""

    def __init__(self) -> None:
        self.started: float | None = None

    def execute(self, sql, parameters, settings):
        if self.started is None:
            raise OSError("ClickHouse is down")
        assert parameters["service"].startswith("dfe-receiver")
        if "names" in parameters:
            return [("start_time_seconds", self.started)]
        return [(self.started, 1)]


@pytest.fixture
def otel(monkeypatch) -> _Otel:
    held = _Otel()
    monkeypatch.setattr(ingest_api, "get_interactive_clickhouse_client", lambda settings: held)
    return held


def _compose(app, tmp_path) -> GitCrud:
    """``_wire`` on a deployment that renders the receiver's config itself, rendered once."""
    gc = _wire(app, tmp_path)
    app.state.settings.deployment.target = "docker"
    app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
    appconfig.render(gc, app.state.settings)
    return gc


def _restarts(client, headers) -> dict[str, list[str]]:
    """Each listener still waiting on a restart, with the commands it waits on."""
    resp = client.get(LISTENERS, headers=headers)
    assert resp.status_code == 200, resp.text
    return {i["name"]: i["restart_required"] for i in resp.json()["items"] if i["restart_required"]}


class TestAChangeWaitingOnARestart:
    """With no chart to restart the receiver, the list says which changes it has yet to take."""

    def test_a_close_is_reported_until_the_receiver_starts_again(
        self, client, app, admin_headers, orgs, tmp_path, otel
    ):
        _compose(app, tmp_path)
        before = _restarts(client, admin_headers)
        closed = client.post(f"{LISTENERS}/grpc/close", headers=admin_headers).json()

        otel.started = time.time() - 3600
        waiting = _restarts(client, admin_headers)
        otel.started = None
        unread = _restarts(client, admin_headers)
        otel.started = time.time() + 1
        taken = _restarts(client, admin_headers)
        otel.started = None
        forgotten = _restarts(client, admin_headers)

        assert before == {}
        assert closed["restart_required"]
        assert list(waiting) == ["grpc"]
        assert waiting["grpc"][0] in closed["restart_required"]
        assert unread == waiting
        assert taken == {}
        assert forgotten == {}

    @pytest.mark.parametrize("listener", ["http", "splunk_hec", "prometheus_rw"])
    def test_a_listener_that_reloads_its_auth_waits_on_none(
        self, client, app, admin_headers, orgs, tmp_path, otel, listener
    ):
        _compose(app, tmp_path)
        closed = client.post(f"{LISTENERS}/{listener}/close", headers=admin_headers).json()
        opened = client.post(f"{LISTENERS}/{listener}/open", headers=admin_headers).json()

        assert closed["restart_required"] == []
        assert opened["restart_required"] == []
        assert _restarts(client, admin_headers) == {}

    @pytest.mark.parametrize("listener", ["http", "splunk_hec", "prometheus_rw"])
    def test_the_auth_a_listener_reloads_reaches_its_rendered_config(
        self, client, app, admin_headers, orgs, tmp_path, otel, listener
    ):
        _compose(app, tmp_path)
        receiver = catalogue.descriptor("dfe-receiver")
        target = tmp_path / "app-config" / receiver.service / receiver.config_file
        section = LISTENER_SECTIONS[listener]

        modes = []
        for action in ("close", "open"):
            client.post(f"{LISTENERS}/{listener}/{action}", headers=admin_headers)
            config = yaml_load_string(target.read_text(encoding="utf-8"))
            modes.append(get_path(config, f"{section}.auth.mode"))

        assert modes == ["bearer", "none"]

    @pytest.mark.parametrize(("later", "waits"), [(0, True), (1, False)])
    def test_a_start_in_the_second_of_the_write_has_not_taken_it(
        self, client, app, admin_headers, orgs, tmp_path, otel, later, waits
    ):
        _compose(app, tmp_path)
        _close(client, admin_headers, "grpc")
        since = appconfig.listener_restarts(app.state.settings)["grpc"].since
        otel.started = float(int(since) + later)

        assert ("grpc" in _restarts(client, admin_headers)) is waits

    def test_an_open_is_reported_the_same_way(
        self, client, app, admin_headers, orgs, tmp_path, otel
    ):
        _compose(app, tmp_path)
        _close(client, admin_headers, "grpc")
        otel.started = time.time() + 1
        assert _restarts(client, admin_headers) == {}

        otel.started = time.time() - 3600
        client.post(f"{LISTENERS}/grpc/open", headers=admin_headers)

        assert list(_restarts(client, admin_headers)) == ["grpc"]
        assert _listeners(client, admin_headers)["grpc"] == (False, 0)

    def test_a_credential_that_closes_one_is_reported(
        self, client, app, admin_headers, orgs, tmp_path, otel
    ):
        _compose(app, tmp_path)

        _create(client, admin_headers, listeners=["otlp"])

        assert list(_restarts(client, admin_headers)) == ["otlp"]

    def test_a_command_stored_with_its_old_prefix_is_given_bare(
        self, client, app, admin_headers, orgs, tmp_path, otel
    ):
        _compose(app, tmp_path)
        (tmp_path / "app-config" / ".listener-restarts.yaml").write_text(
            "http:\n  since: 1.0\n  telemetry_name: dfe-receiver\n"
            "  command: 'restart required: make apply SERVICES=dfe-receiver'\n",
            encoding="utf-8",
        )

        assert _restarts(client, admin_headers) == {"http": ["make apply SERVICES=dfe-receiver"]}

    def test_a_chart_deployment_reports_none(
        self, client, app, admin_headers, orgs, tmp_path, otel
    ):
        _wire(app, tmp_path)

        _close(client, admin_headers, "http")

        assert _restarts(client, admin_headers) == {}


class TestYourOrg:
    def test_a_fresh_boot_has_none(self, client, admin_headers):
        resp = client.get("/api/v1/system/organisation", headers=admin_headers)

        assert resp.status_code == 200
        assert resp.json() == {"name": None, "display_name": None}
        assert "ETag" not in resp.headers
        assert client.get("/api/v1/orgs/default", headers=admin_headers).status_code == 404

    def test_naming_one_reports_it(self, client, admin_headers, orgs):
        resp = _name_your_org(client, admin_headers, "acme")

        assert resp.status_code == 200, resp.text
        read = client.get("/api/v1/system/organisation", headers=admin_headers)
        assert read.json() == {"name": "acme", "display_name": ""}
        assert read.headers["ETag"] == resp.headers["ETag"]

    def test_changing_it_takes_the_current_etag(self, client, admin_headers, orgs):
        etag = _name_your_org(client, admin_headers, "acme").headers["ETag"]

        resp = client.put(
            "/api/v1/system/organisation",
            json={"name": "beta"},
            headers={**admin_headers, "If-Match": etag},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "beta"

    @pytest.mark.parametrize(
        ("precondition", "status"),
        [({}, 428), ({"If-None-Match": "*"}, 412), ({"If-Match": '"stale"'}, 412)],
        ids=["none", "create_over_one", "stale"],
    )
    def test_a_change_without_the_current_etag_is_refused(
        self, client, admin_headers, orgs, precondition, status
    ):
        _name_your_org(client, admin_headers, "acme")

        resp = client.put(
            "/api/v1/system/organisation",
            json={"name": "beta"},
            headers={**admin_headers, **precondition},
        )

        assert resp.status_code == status
        assert (
            client.get("/api/v1/system/organisation", headers=admin_headers).json()["name"]
            == "acme"
        )

    def test_a_dry_run_names_nothing(self, client, admin_headers, orgs):
        resp = client.put(
            "/api/v1/system/organisation?dry_run=true",
            json={"name": "acme"},
            headers={**admin_headers, "If-None-Match": "*"},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "acme"
        assert (
            client.get("/api/v1/system/organisation", headers=admin_headers).json()["name"] is None
        )

    @pytest.mark.parametrize("name", ["ghost", "beta"], ids=["unregistered", "disabled"])
    def test_an_org_that_cannot_hold_records_is_refused(self, client, admin_headers, orgs, name):
        client.put("/api/v1/orgs/beta", json={"enabled": False}, headers=admin_headers)

        resp = _name_your_org(client, admin_headers, name)

        assert resp.status_code == 422
        assert resp.json()["code"] == "unknown_org"

    def test_an_unreadable_doc_is_reported_and_replaced(
        self, client, admin_headers, api_settings, orgs
    ):
        doc = Path(api_settings.config_dir) / PLAIN_FILE
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("- not\n- a mapping\n", encoding="utf-8")

        read = client.get("/api/v1/system/organisation", headers=admin_headers)
        deleted = client.delete("/api/v1/orgs/beta", headers=admin_headers)
        replaced = _name_your_org(client, admin_headers, "acme")

        assert (read.status_code, read.json()["code"]) == (409, "home_org_unreadable")
        assert (deleted.status_code, deleted.json()["code"]) == (409, "home_org")
        assert replaced.status_code == 200, replaced.text

    def test_a_doc_naming_a_lost_org_is_replaced(self, client, admin_headers, api_settings, orgs):
        doc = Path(api_settings.config_dir) / PLAIN_FILE
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("name: ghost\n", encoding="utf-8")

        read = client.get("/api/v1/system/organisation", headers=admin_headers)
        replaced = _name_your_org(client, admin_headers, "acme")

        assert ("ETag" in read.headers, read.json()["display_name"]) == (False, None)
        assert replaced.status_code == 200, replaced.text

    def test_it_survives_a_delete(self, client, admin_headers, orgs):
        _name_your_org(client, admin_headers, "acme")

        resp = client.delete("/api/v1/orgs/acme", headers=admin_headers)

        assert resp.status_code == 409
        assert resp.json()["code"] == "home_org"
        assert client.get("/api/v1/orgs/acme", headers=admin_headers).status_code == 200

    def test_it_cannot_be_disabled(self, client, admin_headers, orgs):
        _name_your_org(client, admin_headers, "acme")

        resp = client.put("/api/v1/orgs/acme", json={"enabled": False}, headers=admin_headers)

        assert resp.status_code == 409
        assert resp.json()["code"] == "home_org"

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("post", "/api/v1/orgs", {"name": "unassigned"}),
            ("post", "/api/v1/orgs", {"name": "zeta", "org_ids": ["zeta", "unassigned"]}),
            ("put", "/api/v1/orgs/acme", {"org_ids": ["unassigned"]}),
        ],
        ids=["as_a_name", "as_a_tenant_id", "added_later"],
    )
    def test_no_org_may_hold_unassigned(self, client, admin_headers, orgs, method, path, body):
        resp = getattr(client, method)(path, json=body, headers=admin_headers)

        assert resp.status_code == 422, resp.text
        assert "no org may hold it" in resp.text

    def test_an_org_named_default_is_ordinary(self, client, admin_headers):
        client.post("/api/v1/orgs", json={"name": "default"}, headers=admin_headers)

        resp = client.delete("/api/v1/orgs/default", headers=admin_headers)

        assert resp.status_code == 204, resp.text


class TestOrgDelete:
    @pytest.mark.parametrize("kind", ["plain", "site"])
    @pytest.mark.parametrize("caller", ["operator", "held to beta"])
    def test_an_org_another_org_s_credential_names_is_kept(
        self, client, app, admin_headers, api_settings, sources, caller, kind
    ):
        if kind == "plain":
            made = _create(client, admin_headers, "north", orgs=["acme", "beta"])
        else:
            made = _site(client, admin_headers, writes=_writes(beta=["dns"]))
        assert made.status_code == 201, made.text
        if caller == "operator":
            resp = client.delete("/api/v1/orgs/beta", headers=admin_headers)
        else:
            define_role(app, "org_reader", ["org:read"], scoped=True)
            define_role(app, "org_remover", ["org:delete"], scoped=False)
            roles = ["org_reader", "org_remover"]
            held = caller_in_group(app, api_settings, "remover", roles=roles, org_ids=["beta"])
            resp = held.delete("/api/v1/orgs/beta")

        assert (resp.status_code, resp.json()["code"]) == (409, "org_bound"), resp.text
        for named in ("north", "acme"):
            assert (named in resp.text) == (caller == "operator"), resp.text
        assert app.state.org_registry.get("beta") is not None

    @pytest.mark.parametrize("after", [1, 2], ids=["closing-listeners", "past-every-check"])
    @pytest.mark.parametrize("kind", ["writes-it", "owned-by-it", "forwards-to-it"])
    def test_no_credential_can_depend_on_an_org_being_deleted(
        self, client, app, admin_headers, sources, replica_b, monkeypatch, after, kind
    ):
        gamma = _site(client, admin_headers, "far", "gamma", writes=_writes(gamma=["dns"]))
        assert gamma.status_code == 201, gamma.text
        registry = app.state.org_registry
        real = registry.hold_listeners
        calls: list[str] = []
        raced = []

        def write():
            if kind == "writes-it":
                return _site(replica_b, admin_headers, writes=_writes(gamma=["dns"]))
            if kind == "owned-by-it":
                url = SITES.format(org="gamma", name="north")
                body = {"listeners": ["grpc"]}
                return replica_b.put(url, json=body, headers={**admin_headers, **CREATE})
            return _site(replica_b, admin_headers, forwards=["far"])

        def then_written(name, **kwargs):
            held = real(name, **kwargs)
            calls.append(name)
            if len(calls) == after:
                raced.append(write())
            return held

        monkeypatch.setattr(registry, "hold_listeners", then_written)
        resp = client.delete("/api/v1/orgs/gamma", headers=admin_headers)

        assert resp.status_code == 204, resp.text
        [refused] = raced
        assert (refused.status_code, refused.json()["code"]) == (409, "conflict"), refused.text
        assert "is being deleted" in refused.json()["detail"]
        assert _record(app, "north") is None
        assert not registry.being_deleted("gamma")

    @pytest.mark.parametrize(
        "write", [_delete_org, _disable_with_new_ids], ids=["org-deleted", "org-disabled"]
    )
    def test_a_hunt_write_that_fails_leaves_every_token_on_the_receiver(
        self, client, app, admin_headers, orgs, monkeypatch, write
    ):
        token = _create(client, admin_headers, listeners=["http"])
        assert token.status_code == 201, token.text
        refused = _raising(SecretsError("the hunt store refused the write"))
        monkeypatch.setattr(orgs_api, "store_hunt_tenant_ids", refused)

        resp = write(client, admin_headers)

        assert resp.status_code == 503, resp.text
        assert token.json()["token"] in _bearer(app, "http")

    def test_an_org_takes_its_own_credentials_and_their_tokens_with_it(
        self, client, app, admin_headers, orgs
    ):
        token = _create(client, admin_headers).json()["token"]

        resp = client.delete("/api/v1/orgs/acme", headers=admin_headers)

        assert resp.status_code == 204, resp.text
        assert app.state.org_registry.ingest_credentials.get("agents") is None
        assert token not in _bearer(app, "http")
        assert _stored_tokens(app, "agents") == []


class TestTheMirrorSecret:
    """With DFE_ENGINE_INGEST_BEARER_SECRET set, a write also reaches the Secret the receiver mounts."""

    SA_TOKEN = "service-account-token-placeholder"

    def test_a_minted_token_reaches_the_secret(self, client, app, admin_headers, orgs, tmp_path):
        token_file = tmp_path / "sa-token"
        token_file.write_text(self.SA_TOKEN, encoding="utf-8")
        with local_kube_api(self.SA_TOKEN) as kube:
            kube.create_empty()
            app.state.bearer_mirror = mirror_for(kube, token_file)

            token = _create(client, admin_headers, listeners=["http"]).json()["token"]

            assert kube.data()["http"] == f"agents:{token}\n"
            assert kube.data()["otlp"] == "\n"

    def test_a_secret_that_refuses_is_503_like_the_backend(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        token_file = tmp_path / "sa-token"
        token_file.write_text(self.SA_TOKEN, encoding="utf-8")
        with local_kube_api(self.SA_TOKEN) as kube:
            app.state.bearer_mirror = mirror_for(kube, token_file)

            resp = _create(client, admin_headers, listeners=["http"])

            assert resp.status_code == 503, resp.text
            assert resp.json()["code"] == "secrets_unavailable"
            assert client.get("/api/v1/orgs", headers=admin_headers).status_code == 200

    def test_a_create_the_bearer_secrets_refuse_leaves_no_credential(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        # The caller got no token, so a record left behind is a credential no sender can use.
        token_file = tmp_path / "sa-token"
        token_file.write_text(self.SA_TOKEN, encoding="utf-8")
        with local_kube_api(self.SA_TOKEN) as kube:
            app.state.bearer_mirror = mirror_for(kube, token_file)

            refused = _create(client, admin_headers, listeners=["http"])

            assert refused.status_code == 503, refused.text
            assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
            assert _stored_tokens(app, "agents") == []
            assert "agents:" not in _bearer(app, "http")
            assert app.state.org_registry.token_listeners.get() == {"http"}
            assert "stays closed" in refused.json()["detail"]

            kube.create_empty()
            retried = _create(client, admin_headers, listeners=["http"])

            assert retried.status_code == 201, retried.text
            assert kube.data()["http"] == f"agents:{retried.json()['token']}\n"

    def test_a_rotate_the_secret_refuses_hands_over_the_token_and_says_so(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        # The engine's own store holds the new token, so its sender must be handed it.
        token_file = tmp_path / "sa-token"
        token_file.write_text(self.SA_TOKEN, encoding="utf-8")
        with local_kube_api(self.SA_TOKEN) as kube:
            kube.create_empty()
            app.state.bearer_mirror = mirror_for(kube, token_file)
            created = _create(client, admin_headers, listeners=["http"]).json()
            kube.granted.clear()

            rotated = _rotate(client, admin_headers)

            assert rotated.status_code == 200, rotated.text
            assert "may still take the old token" in rotated.json()["apps_sync_error"]
            assert kube.data()["http"] == f"agents:{created['token']}\n"

            kube.granted.add((NAMESPACE, SECRET))
            resync_bearer_tokens(
                app.state.org_registry, app.state.dfe_secrets, app.state.bearer_mirror
            )

            assert kube.data()["http"] == f"agents:{rotated.json()['token']}\n"

    @REVOCATIONS
    def test_a_revocation_the_secret_refuses_changes_no_record(
        self, client, app, admin_headers, orgs, tmp_path, revoke
    ):
        token_file = tmp_path / "sa-token"
        token_file.write_text(self.SA_TOKEN, encoding="utf-8")
        with local_kube_api(self.SA_TOKEN) as kube:
            kube.create_empty()
            app.state.bearer_mirror = mirror_for(kube, token_file)
            token = _create(client, admin_headers, listeners=["http", "grpc"]).json()["token"]
            kube.granted.clear()

            refused = revoke(client, admin_headers)

            assert refused.status_code == 503, refused.text
            assert _unchanged(client, app, admin_headers, revoke)
            assert kube.data()["http"] == f"agents:{token}\n"

            kube.granted.add((NAMESPACE, SECRET))

            assert revoke(client, admin_headers).is_success
            assert kube.data()["http"] == "\n"

    def test_a_revocation_the_secret_refused_reaches_it_once_the_api_is_back(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
        kube_health().bind(KubeMetrics(manager))
        token_file = tmp_path / "sa-token"
        token_file.write_text(self.SA_TOKEN, encoding="utf-8")
        with local_kube_api(self.SA_TOKEN) as kube:
            kube.create_empty()
            app.state.bearer_mirror = mirror_for(kube, token_file)
            created = _create(client, admin_headers, listeners=["http"])
            etag = {"If-Match": created.headers["ETag"]}
            kube.granted.clear()
            revoked = client.delete(f"{BASE}/agents", headers={**admin_headers, **etag})
            held = kube.data()["http"]
            down = 'kubernetes_api_up{use="bearer_token_mirror"} 0.0' in manager.metrics_text

            kube.granted.add((NAMESPACE, SECRET))
            # No call reaches the engine from here, so only its own retry can write the Secret.
            back = 'kubernetes_api_up{use="bearer_token_mirror"} 1.0'
            deadline = time.monotonic() + 30
            while back not in manager.metrics_text and time.monotonic() < deadline:
                time.sleep(0.05)

            assert revoked.status_code == 503, revoked.text
            assert held == f"agents:{created.json()['token']}\n"
            assert down
            assert kube.data()["http"] == "\n"
            assert back in manager.metrics_text
            assert kube_health().broken() == []
            assert _record(app) is not None
            assert _delete(client, admin_headers).status_code == 200
            assert _record(app) is None

    def test_a_secret_recreated_empty_is_refilled_by_the_next_reconcile(
        self, client, app, admin_headers, orgs, tmp_path
    ):
        _wire(app, tmp_path)
        token_file = tmp_path / "sa-token"
        token_file.write_text(self.SA_TOKEN, encoding="utf-8")
        with local_kube_api(self.SA_TOKEN) as kube:
            kube.create_empty()
            app.state.bearer_mirror = mirror_for(kube, token_file)
            token = _create(client, admin_headers, listeners=["http"]).json()["token"]
            # As Argo's self-heal recreates it after a delete: empty, no credential write behind it.
            kube.create_empty()

            resp = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

            assert resp.status_code == 200, resp.text
            assert kube.data()["http"] == f"agents:{token}\n"
            assert kube.data()["otlp"] == "\n"

    def test_a_mirror_with_no_api_server_never_stops_startup(self, api_settings, monkeypatch):
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
        monkeypatch.delenv("KUBERNETES_SERVICE_PORT", raising=False)
        api_settings.ingest = IngestSettings(bearer_secret="dfe-ingest-bearer-tokens")
        app = create_app_without_reauth(settings=api_settings)
        try:
            with TestClient(app, raise_server_exceptions=False) as started:
                assert app.state.bearer_mirror is not None
                assert started.get("/livez").status_code == 200
        finally:
            _registries.clear()


def _lands_during_the_revoke(monkeypatch, write: Callable[[], None]) -> None:
    """Make *write* land once a delete has taken its token off, before its record goes."""
    real = credentials_api._sync_tokens

    def synced(request):
        monkeypatch.setattr(credentials_api, "_sync_tokens", real)
        real(request)
        write()

    monkeypatch.setattr(credentials_api, "_sync_tokens", synced)


def _removed_at_the_unlink(monkeypatch) -> None:
    """Have another writer take a credential's record just as this one removes it."""
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.parent.name == "ingest-credentials" and self.suffix == ".yaml":
            real(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)


def _delete_and_create(client, headers):
    assert _delete(client, headers).status_code == 200
    return _create(client, headers, listeners=["http", "grpc"])


@pytest.fixture
def replica_b(client, api_settings) -> Generator[TestClient]:
    """A second engine on the same config and secrets directories, as another replica runs."""
    with TestClient(
        create_app_without_reauth(settings=api_settings), raise_server_exceptions=False
    ) as other:
        yield other


@pytest.fixture
def lockless_b(replica_b, monkeypatch) -> TestClient:
    """A second engine whose lock holds nothing back, as on a mount that keeps locks to one host."""
    registry = replica_b.app.state.org_registry
    monkeypatch.setattr(registry, "bearer_lock", nullcontext())
    monkeypatch.setattr(registry.ingest_credentials, "_lock", nullcontext())
    return replica_b


class TestTwoReplicasWritingOneCredential:
    """The write that loses touches nothing the winner wrote, its token above all."""

    @pytest.mark.parametrize(
        "theirs", [_rotate, _edit_off, _delete_and_create], ids=["rotate", "edit", "re-created"]
    )
    def test_a_write_made_during_a_deletes_revoke_is_kept(
        self, client, app, admin_headers, orgs, lockless_b, monkeypatch, theirs, audit_events
    ):
        token = _create(client, admin_headers, listeners=["http"]).json()["token"]
        won = {}

        def b_writes() -> None:
            won["resp"] = theirs(lockless_b, admin_headers)
            won["record"] = _record(app)

        _lands_during_the_revoke(monkeypatch, b_writes)

        lost = _delete(client, admin_headers)

        assert won["resp"].is_success, won["resp"].text
        assert lost.status_code == 409, lost.text
        assert lost.json()["code"] == "conflict"
        assert "off the receiver" in lost.json()["detail"]
        assert "rotate it" in lost.json()["detail"]
        assert "resource.ingest_credential.revoked" in [e["event"] for e in audit_events]
        assert _record(app) == won["record"]
        assert token not in _bearer(app, "http")
        if minted := won["resp"].json().get("token"):
            assert minted in _bearer(app, "http")

    @pytest.mark.parametrize("when", ["during-the-revoke", "at-the-unlink"])
    def test_a_delete_that_finds_its_credential_gone_answers_as_a_repeat_does(
        self, client, app, admin_headers, orgs, lockless_b, monkeypatch, when
    ):
        etag = _create(client, admin_headers, listeners=["http"]).headers["ETag"]
        if when == "during-the-revoke":
            _lands_during_the_revoke(monkeypatch, lambda: _delete(lockless_b, admin_headers))
        else:
            _removed_at_the_unlink(monkeypatch)

        lost = _delete(client, admin_headers, etag=etag)
        repeat = _delete(client, admin_headers, etag=etag)

        assert (lost.status_code, lost.json()["code"]) == (404, "not_found"), lost.text
        assert (repeat.status_code, repeat.json()["code"]) == (404, "not_found"), repeat.text
        assert _record(app) is None

    @pytest.mark.parametrize(
        "mine", [_delete, _edit_off], ids=["delete", "edit-dropping-a-listener"]
    )
    @pytest.mark.parametrize(
        ("theirs", "status"), [(_rotate, 409), (_delete, 412)], ids=["rotate", "delete"]
    )
    def test_a_write_made_while_the_list_is_confirmed_is_kept(
        self,
        client,
        app,
        admin_headers,
        orgs,
        replica_b,
        monkeypatch,
        mine,
        theirs,
        status,
    ):
        _create(client, admin_headers, listeners=["http"])
        won = {}

        def peer_writes() -> None:
            won["resp"] = theirs(replica_b, admin_headers)
            won["record"] = replica_b.get(f"{BASE}/agents", headers=admin_headers).json()
            won["bearer"] = _bearer(app, "http")
            won["tokens"] = _stored_tokens(app, "agents")

        _lands_during_the_list_write(monkeypatch, app, peer_writes)

        lost = mine(client, admin_headers)

        assert won["resp"].status_code == 200, won["resp"].text
        assert lost.status_code == status, lost.text
        assert client.get(f"{BASE}/agents", headers=admin_headers).json() == won["record"]
        assert _bearer(app, "http") == won["bearer"]
        assert _stored_tokens(app, "agents") == won["tokens"]

    def test_an_edit_beaten_once_its_token_is_off_puts_the_winners_back(
        self, client, app, admin_headers, orgs, lockless_b, monkeypatch
    ):
        _create(client, admin_headers, listeners=["http"])
        credentials = app.state.org_registry.ingest_credentials
        revoking = credentials._revoking
        won = {}

        def beaten(credential) -> None:
            won["token"] = _rotate(lockless_b, admin_headers).json()["token"]
            revoking(credential)

        monkeypatch.setattr(credentials, "_revoking", beaten)

        lost = _edit_off(client, admin_headers)

        assert (lost.status_code, lost.json()["code"]) == (409, "conflict"), lost.text
        assert _bearer(app, "http") == f"agents:{won['token']}\n"

    def test_an_org_disable_beaten_once_its_token_is_off_puts_it_back(
        self, client, app, admin_headers, orgs, lockless_b, monkeypatch
    ):
        token = _create(client, admin_headers, listeners=["http"]).json()["token"]
        registry = app.state.org_registry
        revoke = registry.revoke_org
        calls = []

        def beaten(name) -> None:
            calls.append(name)
            # The second revoke is the one the org write makes under its lock.
            if len(calls) == 2:
                renamed = lockless_b.put(
                    f"/api/v1/orgs/{name}",
                    json={"display_name": "Beaten"},
                    headers=admin_headers,
                )
                assert renamed.status_code == 200, renamed.text
            revoke(name)

        monkeypatch.setattr(registry, "revoke_org", beaten)

        lost = _disable(client, admin_headers)

        assert (lost.status_code, lost.json()["code"]) == (409, "conflict"), lost.text
        assert registry.get("acme").enabled
        assert _bearer(app, "http") == f"agents:{token}\n"

    @pytest.mark.parametrize(
        "theirs",
        [_disable, _edit_off, _delete, _rotate],
        ids=["org-disabled", "edit-off", "delete", "rotate"],
    )
    def test_a_sync_storing_the_list_writes_what_a_peer_left(
        self, client, app, admin_headers, orgs, lockless_b, monkeypatch, theirs
    ):
        _create(client, admin_headers, listeners=["http"])
        app.state.org_registry.token_listeners.release(["http"], actor="test")
        won = {}

        def peer_writes() -> None:
            won["resp"] = theirs(lockless_b, admin_headers)
            won["bearer"] = _bearer(app, "http")

        _lands_during_the_list_write(monkeypatch, app, peer_writes)

        resync_bearer_tokens(app.state.org_registry, app.state.dfe_secrets, None)

        assert won["resp"].status_code == 200, won["resp"].text
        assert _bearer(app, "http") == won["bearer"]

    @pytest.mark.parametrize("listener", ["http", "grpc"], ids=["keeping", "moving"])
    def test_a_rotate_leaves_its_old_token_dead_when_a_peer_puts_the_old_record_back(
        self, client, app, admin_headers, orgs, monkeypatch, listener
    ):
        old = _create(client, admin_headers, listeners=["http"]).json()["token"]
        stale = present(_record(app)).model_copy(update={"listeners": [listener]})
        real = credentials_api._drop_quietly

        def peer_writes_first(secrets, credential) -> None:
            monkeypatch.setattr(credentials_api, "_drop_quietly", real)
            # An edit read before the rotate lands, and is synced, while the old token is stored.
            app.state.org_registry.ingest_credentials.put(stale, current=_record(app))
            resync_bearer_tokens(app.state.org_registry, app.state.dfe_secrets, None)
            real(secrets, credential)

        monkeypatch.setattr(credentials_api, "_drop_quietly", peer_writes_first)

        rotated = _rotate(client, admin_headers)

        assert rotated.status_code == 200, rotated.text
        assert old not in _bearer(app, "http") + _bearer(app, "grpc")

    def test_a_create_made_while_the_list_is_confirmed_is_kept(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        won = {}

        def peer_creates() -> None:
            won["resp"] = _create(replica_b, admin_headers, listeners=["http"])

        _lands_during_the_list_write(monkeypatch, app, peer_creates)

        lost = _create(client, admin_headers, listeners=["http"])

        assert won["resp"].status_code == 201, won["resp"].text
        assert lost.status_code == 412, lost.text
        assert _stored_tokens(app, "agents") == [won["resp"].json()["token"]]

    def test_a_create_that_loses_leaves_the_winner_s_token(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        won = {}

        def b_creates_it() -> None:
            won["resp"] = _create(replica_b, admin_headers, listeners=["http"])

        _first_write_lands_before(monkeypatch, app, "put", b_creates_it)

        lost = _create(client, admin_headers, listeners=["http"])

        assert won["resp"].status_code == 201, won["resp"].text
        assert lost.status_code == 412, lost.text
        assert _bearer(app, "http") == f"agents:{won['resp'].json()['token']}\n"
        assert _stored_tokens(app, "agents") == [won["resp"].json()["token"]]

    def test_a_rotate_that_loses_leaves_the_winner_s_token(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        _create(client, admin_headers, listeners=["http"])
        won = {}

        def b_rotates_it() -> None:
            won["resp"] = replica_b.post(f"{BASE}/agents/rotate", headers=admin_headers)

        _first_write_lands_before(monkeypatch, app, "put", b_rotates_it)

        lost = client.post(f"{BASE}/agents/rotate", headers=admin_headers)

        assert won["resp"].status_code == 200, won["resp"].text
        # It sent no If-Match, so no precondition failed: it lost a race, which a retry wins.
        assert lost.status_code == 409, lost.text
        assert lost.json()["code"] == "conflict"
        assert _bearer(app, "http") == f"agents:{won['resp'].json()['token']}\n"
        assert _stored_tokens(app, "agents") == [won["resp"].json()["token"]]

    def test_an_update_a_rotate_beats_leaves_the_rotated_token_working(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        created = _create(client, admin_headers, listeners=["http"])
        won = {}

        def b_rotates_it() -> None:
            won["resp"] = replica_b.post(f"{BASE}/agents/rotate", headers=admin_headers)

        _first_write_lands_before(monkeypatch, app, "put", b_rotates_it)

        lost = client.put(
            f"{BASE}/agents",
            json={"listeners": ["http", "otlp"]},
            headers={**admin_headers, "If-Match": created.headers["ETag"]},
        )

        assert won["resp"].status_code == 200, won["resp"].text
        assert lost.status_code == 409, lost.text
        assert lost.json()["code"] == "conflict"
        token = won["resp"].json()["token"]
        assert _bearer(app, "http") == f"agents:{token}\n"
        assert _stored_tokens(app, "agents") == [token]
        assert client.get(f"{BASE}/agents", headers=admin_headers).json()["listeners"] == ["http"]

    def test_an_update_another_update_beats_is_412_and_keeps_that_binding(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        created = _create(client, admin_headers)
        etag = created.headers["ETag"]
        won = {}

        def b_updates_it() -> None:
            won["resp"] = replica_b.put(
                f"{BASE}/agents",
                json={"listeners": ["otlp"]},
                headers={**admin_headers, "If-Match": etag},
            )

        _first_write_lands_before(monkeypatch, app, "put", b_updates_it)

        lost = client.put(
            f"{BASE}/agents",
            json={"listeners": ["http"]},
            headers={**admin_headers, "If-Match": etag},
        )

        assert won["resp"].status_code == 200, won["resp"].text
        assert lost.status_code == 412, lost.text
        assert lost.json()["code"] == "etag_mismatch"
        held = client.get(f"{BASE}/agents", headers=admin_headers)
        assert held.json()["listeners"] == ["otlp"]
        assert _bearer(app, "otlp") == f"agents:{created.json()['token']}\n"

    def test_a_delete_a_rotate_beats_keeps_the_credential_and_its_new_token(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        created = _create(client, admin_headers, listeners=["http"])
        won = {}

        def b_rotates_it() -> None:
            won["resp"] = replica_b.post(f"{BASE}/agents/rotate", headers=admin_headers)

        _first_write_lands_before(monkeypatch, app, "delete", b_rotates_it)

        lost = client.delete(
            f"{BASE}/agents", headers={**admin_headers, "If-Match": created.headers["ETag"]}
        )

        assert won["resp"].status_code == 200, won["resp"].text
        assert lost.status_code == 409, lost.text
        assert lost.json()["code"] == "conflict"
        token = won["resp"].json()["token"]
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 200
        assert _bearer(app, "http") == f"agents:{token}\n"
        assert _stored_tokens(app, "agents") == [token]

    def test_a_delete_another_delete_beats_is_412(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        created = _create(client, admin_headers, listeners=["http"])
        etag = created.headers["ETag"]
        won = {}

        def b_deletes_it() -> None:
            won["resp"] = replica_b.delete(
                f"{BASE}/agents", headers={**admin_headers, "If-Match": etag}
            )

        _first_write_lands_before(monkeypatch, app, "delete", b_deletes_it)

        lost = client.delete(f"{BASE}/agents", headers={**admin_headers, "If-Match": etag})

        assert won["resp"].status_code == 200, won["resp"].text
        assert lost.status_code == 412, lost.text
        assert lost.json()["code"] == "resource_missing"
        assert _stored_tokens(app, "agents") == []

    def test_a_delete_spares_the_token_of_a_create_that_followed_it(
        self, client, app, admin_headers, orgs, replica_b, monkeypatch
    ):
        created = _create(client, admin_headers, listeners=["http"])
        credentials = app.state.org_registry.ingest_credentials
        real = credentials._removed
        won = {}

        # Between the record going and its token being dropped, B creates the same id.
        def removed(*args) -> None:
            monkeypatch.setattr(credentials, "_removed", real)
            won["resp"] = _create(replica_b, admin_headers, listeners=["http"])
            real(*args)

        monkeypatch.setattr(credentials, "_removed", removed)

        resp = client.delete(
            f"{BASE}/agents", headers={**admin_headers, "If-Match": created.headers["ETag"]}
        )

        assert resp.status_code == 200, resp.text
        assert won["resp"].status_code == 201, won["resp"].text
        assert _bearer(app, "http") == f"agents:{won['resp'].json()['token']}\n"
        assert _stored_tokens(app, "agents") == [won["resp"].json()["token"]]


def _second_write_dies(monkeypatch, app) -> None:
    """Fail whichever of a mint's two writes, its token or its record, comes second, as a crash would."""
    secrets, credentials = app.state.dfe_secrets, app.state.org_registry.ingest_credentials
    store_secret, store_record = secrets.put, credentials.put
    writes = []

    def write(real, *args, **kwargs):
        writes.append(real)
        if len(writes) == 2:
            raise RuntimeError("the replica died mid-mint")
        return real(*args, **kwargs)

    def put_secret(path, value):
        if not path.startswith(CREDENTIAL_SECRET_PREFIX):
            return store_secret(path, value)
        return write(store_secret, path, value)

    monkeypatch.setattr(secrets, "put", put_secret)
    monkeypatch.setattr(credentials, "put", functools.partial(write, store_record))


class TestAMintCutShortBetweenItsTwoWrites:
    """A mint that dies between its token and its record leaves no record and no token in use."""

    def test_a_create_leaves_no_record_and_no_token(
        self, client, app, admin_headers, orgs, monkeypatch
    ):
        _second_write_dies(monkeypatch, app)

        resp = _create(client, admin_headers, listeners=["http"])

        assert resp.status_code == 500
        assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
        assert _stored_tokens(app, "agents") == []
        assert "agents:" not in _bearer(app, "http")

    def test_a_rotate_leaves_the_old_token_working(
        self, client, app, admin_headers, orgs, monkeypatch
    ):
        created = _create(client, admin_headers, listeners=["http"]).json()
        _second_write_dies(monkeypatch, app)

        resp = client.post(f"{BASE}/agents/rotate", headers=admin_headers)

        assert resp.status_code == 500
        assert _bearer(app, "http") == f"agents:{created['token']}\n"
        assert _stored_tokens(app, "agents") == [created["token"]]
        held = client.get(f"{BASE}/agents", headers=admin_headers).json()
        assert held["rotated_at"] == created["rotated_at"]

    def test_a_token_a_dead_replica_left_behind_is_never_presented(
        self, client, app, admin_headers, orgs
    ):
        # Stored before the replica died, under a token id no record names.
        orphan = IngestCredential(
            name="agents",
            org="acme",
            orgs=["acme"],
            default_org="acme",
            listeners=["http"],
            token_id="dead",
        )
        store_token(app.state.dfe_secrets, orphan, "orphan-token")

        created = _create(client, admin_headers, listeners=["http"]).json()

        assert _bearer(app, "http") == f"agents:{created['token']}\n"


def _bearer_secrets_refuse(monkeypatch, app, error: type[Exception] = SecretsError) -> None:
    """Refuse every write to the receiver's bearer secrets, as a backend gone read-only would."""
    secrets = app.state.dfe_secrets
    store_secret = secrets.put

    def put_secret(path, value):
        if path.startswith(BEARER_SECRET_PREFIX):
            raise error("the secrets backend refused the write")
        return store_secret(path, value)

    monkeypatch.setattr(secrets, "put", put_secret)


def _secrets_fail(
    monkeypatch, app, *, first: int, calls: float, error: type[Exception]
) -> list[str]:
    """Fail *calls* of the secrets backend's calls from its *first* on, returning every call made."""
    secrets = app.state.dfe_secrets
    made: list[str] = []
    for name in ("create", "delete", "get", "put"):

        def call(*args, name=name, real=getattr(secrets, name), **kwargs):
            made.append(name)
            if first <= len(made) < first + calls:
                raise error(f"the secrets backend refused the {name}")
            return real(*args, **kwargs)

        monkeypatch.setattr(secrets, name, call)
    return made


def _registry_fails_after(monkeypatch, app, method: str, calls: int) -> None:
    """Let the registry's *method* run *calls* times, then fail with an error no race explains."""
    credentials = app.state.org_registry.ingest_credentials
    real = getattr(credentials, method)
    made = []

    def write(*args, **kwargs):
        made.append(method)
        if len(made) > calls:
            raise RuntimeError("the credential store went away")
        return real(*args, **kwargs)

    monkeypatch.setattr(credentials, method, write)


def _record(app, name: str = "agents") -> IngestCredential | None:
    """The credential record the registry holds for *name*."""
    return app.state.org_registry.ingest_credentials.get(name)


def _stored_paths(app, name: str) -> list[str]:
    """The secret path of every token the file backend holds for credential *name*."""
    root = Path(app.state.settings.secrets.path) / CREDENTIAL_SECRET_PREFIX
    return sorted(f"{CREDENTIAL_SECRET_PREFIX}/{path.name}" for path in root.glob(f"{name}@*"))


def _record_unreadable_after_put_back_fails(monkeypatch, app) -> None:
    """Fail a create's put-back, then every read of the record, as a store that went away would."""
    credentials = app.state.org_registry.ingest_credentials
    read_record = credentials.get
    failed = []

    def delete(*args, **kwargs):
        failed.append("delete")
        raise RuntimeError("the credential store went away")

    def get(name):
        if failed:
            raise OSError("the credential store went away")
        return read_record(name)

    monkeypatch.setattr(credentials, "delete", delete)
    monkeypatch.setattr(credentials, "get", get)


@contextmanager
def _logged() -> Generator[list[str]]:
    """Each line the engine logs inside the block, with its fields."""
    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG", format="{level.name} {message} {extra}\n")
    try:
        yield lines
    finally:
        logger.remove(sink)


FAILURES = pytest.mark.parametrize(
    ("error", "status"),
    [(SecretsError, 503), (RuntimeError, 500)],
    ids=["secrets-refused", "anything-else"],
)


class TestAPutBackThatLands:
    """A create the bearer secrets fail, whose record is put back, drops the token it minted."""

    @FAILURES
    def test_a_create_drops_its_token(
        self, client, app, admin_headers, orgs, monkeypatch, error, status
    ):
        _bearer_secrets_refuse(monkeypatch, app, error)

        resp = _create(client, admin_headers, listeners=["http"])

        assert resp.status_code == status, resp.text
        assert _record(app) is None
        assert _stored_tokens(app, "agents") == []


def _disk_is_full(monkeypatch) -> None:
    """Refuse the file a credential's record is written out to before it takes its place."""
    real = tempfile.mkstemp

    def full(*args, **kwargs):
        if Path(kwargs.get("dir", "")).name == "ingest-credentials":
            raise OSError(28, "No space left on device")
        return real(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", full)


def _records_will_not_change(monkeypatch) -> None:
    """Fail every write and removal of an org's or credential's record, as a read-only disk would."""
    replace, unlink = os.replace, Path.unlink

    def refuse(target) -> None:
        path = Path(target)
        if path.parent.name in ("orgs", "ingest-credentials") and path.suffix == ".yaml":
            raise OSError(30, "Read-only file system")

    def replacing(source, target, **kwargs):
        refuse(target)
        return replace(source, target, **kwargs)

    def unlinking(self, *args, **kwargs):
        refuse(self)
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replacing)
    monkeypatch.setattr(Path, "unlink", unlinking)


def _unchanged(client, app, headers, revoke) -> bool:
    """Whether the record *revoke* changes still lets the token in on http."""
    if revoke in (_delete, _drop_http):
        held = _record(app)
        return held is not None and "http" in held.listeners
    org = client.get("/api/v1/orgs/acme", headers=headers)
    return org.status_code == 200 and org.json()["enabled"]


def _restore(client, app, headers) -> str:
    """Put back acme, enabled, and ``agents`` on http and grpc, returning its live token."""
    org = client.get("/api/v1/orgs/acme", headers=headers)
    if org.status_code == 404:
        body = {"name": "acme", "org_ids": ["acme-prod", "acme-dev"]}
        assert client.post("/api/v1/orgs", json=body, headers=headers).status_code == 201
    elif not org.json()["enabled"]:
        assert client.put("/api/v1/orgs/acme", json={"enabled": True}, headers=headers).is_success
    if _record(app) is None:
        assert _create(client, headers, listeners=["http", "grpc"]).status_code == 201
    else:
        etag = client.get(f"{BASE}/agents", headers=headers).headers["ETag"]
        put = client.put(
            f"{BASE}/agents",
            json={"listeners": ["http", "grpc"]},
            headers={**headers, "If-Match": etag},
        )
        assert put.status_code == 200, put.text
    resync_bearer_tokens(app.state.org_registry, app.state.dfe_secrets, None)
    token = present(_secret(app, credential_secret_path(present(_record(app)))))
    assert token in _bearer(app, "http")
    return token


def _deleted_names_stay_held(monkeypatch, app) -> None:
    """Refuse every read of a deleted secret, as an AWS recovery window does."""
    secrets = app.state.dfe_secrets
    delete, held = secrets.delete, set()

    def deleting(path):
        delete(path)
        held.add(path)

    def reading(path, *, real):
        if path in held:
            raise SecretNameHeldError("aws", path, 7)
        return real(path)

    monkeypatch.setattr(secrets, "delete", deleting)
    for name in ("get", "get_or_none"):
        read = functools.partial(reading, real=getattr(secrets, name))
        monkeypatch.setattr(secrets, name, read)


def _sync_beside_the_record_change(monkeypatch, app) -> list[threading.Thread]:
    """Start a bearer sync as the first record changes, then refuse every secrets call."""
    replace, unlink = os.replace, Path.unlink
    beside: list[threading.Thread] = []

    def change(target, write):
        path = Path(target)
        watched = path.parent.name in ("orgs", "ingest-credentials") and path.suffix == ".yaml"
        if beside or not watched:
            return write()
        sync = threading.Thread(
            target=resync_bearer_tokens,
            args=(app.state.org_registry, app.state.dfe_secrets, None),
        )
        beside.append(sync)
        sync.start()
        sync.join(timeout=1)
        written = write()
        _secrets_fail(monkeypatch, app, first=1, calls=math.inf, error=SecretsError)
        return written

    def replacing(source, target, **kwargs):
        return change(target, lambda: replace(source, target, **kwargs))

    def unlinking(self, *args, **kwargs):
        return change(self, lambda: unlink(self, *args, **kwargs))

    monkeypatch.setattr(os, "replace", replacing)
    monkeypatch.setattr(Path, "unlink", unlinking)
    return beside


def _list_read_fails(monkeypatch, gc: GitCrud | None, code: int) -> None:
    """Fail every read of the stored closed-listener list with *code*."""
    failure = OSError(code, os.strerror(code))
    if gc is None:
        monkeypatch.setattr(listener_store, "yaml_load", _raising(failure))
        return
    get = gc.get

    def read(*args, **kwargs):
        if kwargs.get("name") == listener_store.NAME:
            raise failure
        return get(*args, **kwargs)

    monkeypatch.setattr(gc, "get", read)


def _create_another(client, headers):
    return _create(client, headers, name="more", listeners=["otlp"])


class TestAWriteUnderAFailingBackend:
    """A rotate never strands its sender, and a delete never leaves a live token unrecorded."""

    def test_an_edit_the_reconcile_rewrites_the_secrets_after_says_nothing(
        self, client, app, admin_headers, orgs, monkeypatch
    ):
        token = _create(client, admin_headers, listeners=["http"]).json()["token"]
        etag = client.get(f"{BASE}/agents", headers=admin_headers).headers["ETag"]
        with monkeypatch.context() as patched:
            failure = SecretsError("the secrets backend refused the write")
            patched.setattr(credentials_api, "sync_bearer_tokens", _raising(failure))

            resp = client.put(
                f"{BASE}/agents",
                json={"listeners": ["http", "otlp"]},
                headers={**admin_headers, "If-Match": etag},
            )

        assert resp.status_code == 200, resp.text
        assert resp.json()["apps_sync_error"] is None
        assert _bearer(app, "otlp") == f"agents:{token}\n"

    def test_an_edit_says_both_when_neither_the_secrets_nor_the_apps_follow(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers, listeners=["http", "grpc"])
        etag = client.get(f"{BASE}/agents", headers=admin_headers).headers["ETag"]
        with monkeypatch.context() as patched:
            failure = SecretsError("the secrets backend refused the write")
            patched.setattr(credentials_api, "sync_bearer_tokens", _raising(failure))
            patched.setattr(ingest_tokens, "sync_bearer_tokens", _raising(failure))
            patched.setattr(sources_api.derived, "plan", _raising(RuntimeError("gone")))

            resp = client.put(
                f"{BASE}/agents",
                json={"listeners": ["grpc", "otlp"]},
                headers={**admin_headers, "If-Match": etag},
            )

        assert resp.status_code == 200, resp.text
        assert "bearer secrets" in resp.json()["apps_sync_error"]
        assert "could not be brought into step" in resp.json()["apps_sync_error"]

    def test_a_failed_create_that_closes_a_listener_tells_the_receiver(
        self, client, app, admin_headers, orgs, tmp_path, monkeypatch
    ):
        gc = _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        appconfig.render_and_report(gc, app.state.settings)
        failure = SecretsError("the secrets backend refused the write")
        monkeypatch.setattr(credentials_api, "sync_bearer_tokens", _raising(failure))

        resp = _create(client, admin_headers, listeners=["grpc"])

        assert resp.status_code == 503, resp.text
        assert _mode(gc, "grpc") == "bearer"
        assert "dfe-receiver" in resp.json()["detail"]

    @pytest.mark.parametrize("error", [SecretsError, RuntimeError])
    def test_an_edit_the_bearer_secrets_fail_after_says_so(
        self, client, app, admin_headers, orgs, monkeypatch, error
    ):
        _create(client, admin_headers, listeners=["http", "grpc"])
        etag = client.get(f"{BASE}/agents", headers=admin_headers).headers["ETag"]
        with monkeypatch.context() as patched:
            failure = error("the secrets backend refused the write")
            patched.setattr(credentials_api, "sync_bearer_tokens", _raising(failure))
            patched.setattr(ingest_tokens, "sync_bearer_tokens", _raising(failure))

            resp = client.put(
                f"{BASE}/agents",
                json={"listeners": ["grpc", "otlp"]},
                headers={**admin_headers, "If-Match": etag},
            )

        assert resp.status_code == 200, resp.text
        assert "bearer secrets" in resp.json()["apps_sync_error"]
        assert present(_record(app)).listeners == ["grpc", "otlp"]

    @WHERE
    @pytest.mark.parametrize(
        ("write", "unreadable"),
        [(_delete, 503), (_create_another, 409)],
        ids=["delete", "create"],
    )
    @pytest.mark.parametrize(
        ("code", "said", "after"),
        [
            (errno.EMFILE, "send the request again", "1"),
            (errno.EIO, "send the request again", "1"),
            (errno.EPERM, "ingest_listeners.yaml", None),
            (errno.ELOOP, "ingest_listeners.yaml", None),
            (errno.ENOTDIR, "ingest_listeners.yaml", None),
        ],
        ids=["too-many-files", "io-error", "not-permitted", "link-loop", "not-a-directory"],
    )
    def test_a_list_read_is_unreadable_only_where_it_stays_so(
        self,
        client,
        app,
        admin_headers,
        orgs,
        tmp_path,
        monkeypatch,
        where,
        write,
        unreadable,
        code,
        said,
        after,
    ):
        gc = _wire(app, tmp_path) if where == "deploy-repo" else None
        _create(client, admin_headers, listeners=["http"])
        with monkeypatch.context() as patched:
            _list_read_fails(patched, gc, code)

            resp = write(client, admin_headers)

        assert resp.status_code == (unreadable if after is None else 503), resp.text
        assert said in resp.json()["detail"]
        assert resp.headers.get("Retry-After") == after
        assert _record(app) is not None
        assert _record(app, "more") is None

    @pytest.mark.parametrize("error", [SecretsError, RuntimeError])
    @pytest.mark.parametrize("calls", [1, 2, math.inf], ids=["once", "twice", "outage"])
    @pytest.mark.parametrize("held", [False, True], ids=["name-freed", "name-held"])
    def test_a_delete_keeps_its_record_until_the_token_is_dead(
        self, client, app, admin_headers, orgs, monkeypatch, held, calls, error
    ):
        if held:
            _deleted_names_stay_held(monkeypatch, app)
        refused = 503 if error is SecretsError else 500
        first = 0

        # Fail the delete's first secrets call, then its second, and so on to its last.
        while True:
            first += 1
            token = _create(client, admin_headers, listeners=["http"]).json()["token"]
            with monkeypatch.context() as patched:
                made = _secrets_fail(patched, app, first=first, calls=calls, error=error)
                resp = _delete(client, admin_headers)
            failed = (first, made, resp.text)
            if _record(app) is not None:
                assert resp.status_code == refused, failed
                assert _delete(client, admin_headers).status_code == 200, failed
            else:
                assert resp.status_code == 200, failed

            assert _record(app) is None, failed
            assert token not in _bearer(app, "http"), failed
            assert app.state.org_registry.token_listeners.get() == {"http"}, failed
            if len(made) < first:
                break

        assert first > 2

    @pytest.mark.parametrize(
        "revoke",
        [_delete, _disable, _delete_org, _drop_http],
        ids=["delete", "org-disabled", "org-deleted", "listener-dropped"],
    )
    def test_a_revocation_whose_record_stays_has_already_taken_the_token(
        self, client, app, admin_headers, orgs, monkeypatch, revoke
    ):
        token = _restore(client, app, admin_headers)
        with monkeypatch.context() as patched:
            _records_will_not_change(patched)

            resp = revoke(client, admin_headers)

        assert resp.status_code == 503, resp.text
        assert "again" in resp.json()["detail"]
        assert _unchanged(client, app, admin_headers, revoke)
        assert token not in _bearer(app, "http")
        sync_bearer_tokens(app.state.org_registry, app.state.dfe_secrets)
        # A delete drops the token's own secret, so no later sync has it to write back.
        comes_back = revoke is not _delete
        assert (token in _bearer(app, "http")) == comes_back
        assert ("next sync" in resp.json()["detail"]) == comes_back
        assert revoke(client, admin_headers).is_success
        assert not _unchanged(client, app, admin_headers, revoke)
        assert token not in _bearer(app, "http")

    @REVOCATIONS
    def test_no_sync_puts_a_token_back_before_its_record_lands(
        self, client, app, admin_headers, orgs, monkeypatch, revoke
    ):
        token = _restore(client, app, admin_headers)
        with monkeypatch.context() as patched:
            beside = _sync_beside_the_record_change(patched, app)

            resp = revoke(client, admin_headers)

            assert len(beside) == 1
            beside[0].join(timeout=30)

        assert resp.is_success, resp.text
        assert token not in _bearer(app, "http")

    @REVOCATIONS
    def test_a_disabled_orgs_token_left_on_the_receiver_is_never_answered_with_success(
        self, client, app, admin_headers, orgs, monkeypatch, revoke
    ):
        token = _restore(client, app, admin_headers)
        assert _disable(client, admin_headers).status_code == 200
        app.state.dfe_secrets.put(bearer_secret_path("http"), f"agents:{token}\n")
        with monkeypatch.context() as patched:
            _bearer_secrets_refuse(patched, app)

            resp = revoke(client, admin_headers)

        assert resp.status_code == 503, resp.text
        assert revoke(client, admin_headers).is_success
        assert token not in _bearer(app, "http")

    @pytest.mark.parametrize("error", [SecretsError, RuntimeError])
    @pytest.mark.parametrize("calls", [1, math.inf], ids=["once", "outage"])
    @pytest.mark.parametrize("held", [False, True], ids=["name-freed", "name-held"])
    @REVOCATIONS
    def test_a_revocation_keeps_its_record_until_the_token_is_off_the_receiver(
        self, client, app, admin_headers, orgs, monkeypatch, revoke, held, calls, error
    ):
        if held:
            _deleted_names_stay_held(monkeypatch, app)
        refused = 503 if error is SecretsError else 500
        first = 0

        # Fail the request's first secrets call, then its second, and so on to its last.
        while True:
            first += 1
            token = _restore(client, app, admin_headers)
            with monkeypatch.context() as patched:
                made = _secrets_fail(patched, app, first=first, calls=calls, error=error)
                resp = revoke(client, admin_headers)
            failed = (first, made, resp.text)
            if _unchanged(client, app, admin_headers, revoke):
                assert resp.status_code == refused, failed
                assert revoke(client, admin_headers).is_success, failed
            else:
                assert resp.is_success, failed

            assert not _unchanged(client, app, admin_headers, revoke), failed
            assert token not in _bearer(app, "http"), failed
            if len(made) < first:
                break

        assert first > 2

    @pytest.mark.parametrize("error", [SecretsError, RuntimeError])
    @pytest.mark.parametrize("calls", [1, 2, math.inf], ids=["once", "twice", "outage"])
    def test_a_rotate_never_strands_its_sender(
        self, client, app, admin_headers, orgs, monkeypatch, calls, error
    ):
        token = _create(client, admin_headers, listeners=["http"]).json()["token"]
        first = 0

        # Fail the rotate's first secrets call, then its second, and so on to its last.
        while True:
            first += 1
            with monkeypatch.context() as patched, _logged() as lines:
                made = _secrets_fail(patched, app, first=first, calls=calls, error=error)
                resp = _rotate(client, admin_headers)
            if len(made) < first:
                break
            failed = (first, made, resp.text)
            receiver = _bearer(app, "http")
            if resp.status_code == 200:
                old, token = token, resp.json()["token"]
                warning = resp.json()["apps_sync_error"]
                if warning is None:
                    assert receiver == f"agents:{token}\n", failed
                else:
                    assert "may still take the old token" in warning, failed
                    assert receiver in (f"agents:{old}\n", f"agents:{token}\n"), failed
                    assert [x for x in lines if x.startswith("ERROR") and "rotate" in x], failed
            else:
                assert receiver == f"agents:{token}\n", failed

            resync_bearer_tokens(app.state.org_registry, app.state.dfe_secrets, None)

            assert _bearer(app, "http") == f"agents:{token}\n", failed

        assert resp.status_code == 200, resp.text
        assert first > 2


def _lands_before_the_put_back(
    monkeypatch, app, write: Callable[[IngestCredentialRegistry], None]
) -> None:
    """Make *write* land just before a create's record is removed, as another replica's would."""
    credentials = app.state.org_registry.ingest_credentials
    real = credentials.delete

    def delete(*args, **kwargs):
        monkeypatch.setattr(credentials, "delete", real)
        write(credentials)
        return real(*args, **kwargs)

    monkeypatch.setattr(credentials, "delete", delete)


def _forward_to_north(credentials: IngestCredentialRegistry) -> None:
    credentials.put(
        IngestCredential(
            name="south",
            org="acme",
            listeners=["http"],
            relay=RelayScope(forwards=["north"]),
        )
    )


def _rewrite_north(credentials: IngestCredentialRegistry) -> None:
    held = credentials.get("north")
    assert held is not None
    scope = RelayScope(writes=[RelayWrites(org="acme", sources=["proxy"])])
    credentials.put(held.model_copy(update={"relay": scope}))


def _lock_out(credentials: IngestCredentialRegistry) -> None:
    raise CredentialLockError("another engine is writing")


class TestAPutBackThatFails:
    """A create the bearer secrets refuse, whose record is not put back."""

    @pytest.mark.parametrize(
        ("beside", "why"),
        [
            (_forward_to_north, "another site forwards to it"),
            (_rewrite_north, "another write changed it"),
        ],
        ids=["forwarded-to", "changed"],
    )
    def test_a_site_another_write_uses_stays_and_is_reported(
        self, client, app, admin_headers, sources, monkeypatch, beside, why
    ):
        _bearer_secrets_refuse(monkeypatch, app)
        _lands_before_the_put_back(monkeypatch, app, beside)

        with _logged() as lines:
            resp = _site(client, admin_headers, writes=_writes(acme=["dns"]))

        assert resp.status_code == 503, resp.text
        detail = resp.json()["detail"]
        assert f"'north' stays, because {why}" in detail
        assert "No credential was created" not in detail
        assert "south" not in detail
        assert _record(app, "north") is not None
        assert [line for line in lines if "not put back" in line]

    def test_a_put_back_run_later_ends_where_a_site_now_forwards_to_it(
        self, client, app, admin_headers, sources, monkeypatch
    ):
        registry = app.state.org_registry
        monkeypatch.setattr(registry, "on_left", None)
        _bearer_secrets_refuse(monkeypatch, app)
        _lands_before_the_put_back(monkeypatch, app, _lock_out)
        resp = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        assert resp.status_code == 503, resp.text
        _forward_to_north(registry.ingest_credentials)

        with _logged() as lines:
            registry.finish_left()

        assert not registry.has_left
        assert _record(app, "north") is not None
        assert [line for line in lines if "not put back" in line]

    def test_a_create_keeps_the_token_its_record_names(
        self, client, app, admin_headers, orgs, monkeypatch
    ):
        _bearer_secrets_refuse(monkeypatch, app)
        _registry_fails_after(monkeypatch, app, "delete", 0)

        resp = _create(client, admin_headers, listeners=["http"])

        assert resp.status_code == 500, resp.text
        named = _record(app)
        assert named is not None
        assert _secret(app, credential_secret_path(named)) is not None
        assert len(_stored_tokens(app, "agents")) == 1

    def test_a_create_keeps_the_token_a_rotate_beside_it_left_working(
        self, client, app, admin_headers, sources, replica_b, monkeypatch
    ):
        _bearer_secrets_refuse(monkeypatch, app)
        kept = []
        _lands_before_the_put_back(
            monkeypatch, app, lambda _: kept.append(_keep(replica_b, admin_headers).status_code)
        )

        resp = _site(client, admin_headers, writes=_writes(acme=["dns"]))

        assert (resp.status_code, kept) == (503, [200]), resp.text
        both = ingest_tokens.live_mints(present(_record(app, "north")))
        assert [_secret(app, credential_secret_path(each)) is None for each in both] == [
            False,
            False,
        ]

    def test_a_record_that_cannot_be_read_keeps_the_token_and_logs_its_path(
        self, client, app, admin_headers, orgs, monkeypatch
    ):
        _bearer_secrets_refuse(monkeypatch, app)
        _record_unreadable_after_put_back_fails(monkeypatch, app)

        with _logged() as lines:
            resp = _create(client, admin_headers, listeners=["http"])

        assert resp.status_code == 500, resp.text
        [path] = _stored_paths(app, "agents")
        assert [line for line in lines if "token kept" in line and path in line]


def test_a_closed_list_that_cannot_be_read_stops_the_write(
    client, app, admin_headers, acme_admin, monkeypatch
):
    """One failed read, then a good one: nothing may be written or closed on the failed one."""
    real, reads = TokenListenerStore.get, []

    def get(self):
        reads.append(1)
        if len(reads) == 1:
            raise UnreadableListenersError("read failed")
        return real(self)

    monkeypatch.setattr(TokenListenerStore, "get", get)
    resp = _create(client, acme_admin)

    assert (resp.status_code, resp.json()["code"]) == (503, "service_unavailable")
    assert client.get(f"{BASE}/agents", headers=admin_headers).status_code == 404
    assert "http" not in app.state.org_registry.token_listeners.get()


BETA = "/api/v1/orgs/beta/ingest-credentials"
WINDOWS_CA = "/etc/dfe-receiver/wec/acme-issuing-ca.pem"


def _kerberos(realm: str = "CORP.ACME.EXAMPLE", **fields: str) -> dict:
    row = {"realm": realm, "account": "svc-dfe-wec", "passwords_secret": "vault:secret/wec:pw"}
    return {"kerberos": {**row, **fields}, "names": [f"*.{realm.lower()}"]}


def _certificate(*names: str) -> dict:
    return {"ca_files": [WINDOWS_CA], "names": list(names or ["*.acme.example"])}


def _windows(client, headers, wec: dict, name="hosts", base=BASE, **body):
    return client.put(
        f"{base}/{name}", json={"wec": wec, **body}, headers={**headers, "If-None-Match": "*"}
    )


@pytest.fixture
def named(app, orgs, monkeypatch) -> None:
    """A deployment whose operator has named the listeners' server certificate, and whose broker answers."""
    monkeypatch.setattr(credentials_api, "ensure_wec_bookmarks", lambda *_: TopicEnsureResult())
    app.state.settings.ingest.wec = WecSettings(cert_file="/wec/tls.crt", key_file="/wec/tls.key")


class TestACredentialForWindowsHosts:
    """It mints no token, binds one org, and every write of one is an operator's."""

    def test_it_reaches_the_receiver_with_a_listener_for_each_method(
        self, client, app, admin_headers, named, tmp_path
    ):
        gc = _wire(app, tmp_path)
        app.state.settings.deployment.namespace = "acme-prod-dfe"

        certificate = _windows(client, admin_headers, _certificate(), name="certs")
        created = _windows(client, admin_headers, _kerberos())

        assert (certificate.status_code, created.status_code) == (201, 201), created.text
        assert created.json()["token"] is None
        assert created.json()["rotated_at"] is None
        assert created.json()["listeners"] == []
        assert _stored_tokens(app, "hosts") == []
        assert "hosts" not in _bearer(app, "http")
        config = gc.get("helmvars", RECEIVER_OVERLAY)["config"]
        one_org = {"orgs": ["acme-prod"], "default_org": "acme-prod"}
        assert config["ingest_bindings"]["credentials"] == {"certs": one_org, "hosts": one_org}
        assert config["wec"]["enabled"] is True
        assert config["wec"]["bookmarks"] == {"deployment": "acme-prod-dfe", "store": "kafka"}
        kerberos, certs = config["wec"]["listeners"]
        assert kerberos["bind_address"] == "0.0.0.0:5986"
        assert kerberos["identities"] == [{"credential": "hosts", **_kerberos()}]
        assert "signatures" not in kerberos["tls"]["exception"]
        assert certs["bind_address"] == "0.0.0.0:5987"
        assert certs["identities"] == [{"credential": "certs", **_certificate()}]
        assert certs["tls"]["exception"]["signatures"] == "public_pki"

        etag = client.get(f"{BASE}/hosts", headers=admin_headers).headers["ETag"]
        for name, left in (("hosts", ["0.0.0.0:5987"]), ("certs", [])):
            tag = etag if name == "hosts" else certificate.headers["ETag"]
            gone = _delete(client, admin_headers, name=name, etag=tag)
            assert gone.status_code == 200, gone.text
            wec = gc.get("helmvars", RECEIVER_OVERLAY)["config"].get("wec") or {}
            assert [entry["bind_address"] for entry in wec.get("listeners", [])] == left
        assert "enabled" not in wec

    def test_a_disabled_org_s_row_stays_with_no_binding(
        self, client, app, admin_headers, named, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _windows(client, admin_headers, _kerberos())

        _disable(client, admin_headers)

        config = gc.get("helmvars", RECEIVER_OVERLAY)["config"]
        assert config["ingest_bindings"] == {"credentials": {}}
        assert config["wec"]["listeners"][0]["identities"][0]["credential"] == "hosts"

    def test_an_org_admin_reads_its_own_and_writes_none(
        self, client, app, admin_headers, acme_admin, named
    ):
        created = _windows(client, admin_headers, _kerberos())
        fresh = {**acme_admin, "If-Match": created.headers["ETag"]}
        denying = {"wec": {**_kerberos(), "denied": ["old.corp.acme.example"]}}

        refused = [
            _windows(client, acme_admin, _certificate(), name="certs"),
            client.put(
                f"{BASE}/certs?dry_run=true", json={"wec": _certificate()}, headers=acme_admin
            ),
            client.put(f"{BASE}/hosts", json=denying, headers=fresh),
            client.put(f"{BASE}/hosts", json={}, headers=fresh),
            _delete(client, acme_admin, name="hosts", etag=created.headers["ETag"]),
        ]

        assert [(r.status_code, r.json()["code"]) for r in refused] == [(403, "forbidden")] * 5
        own = client.get(f"{BASE}/hosts", headers=acme_admin)
        assert (own.status_code, own.json()["wec"]["denied"]) == (200, [])
        assert app.state.org_registry.ingest_credentials.get("certs") is None

    def test_no_row_is_taken_until_the_server_certificate_is_named(
        self, client, app, admin_headers, orgs
    ):
        refused = _windows(client, admin_headers, _kerberos())

        assert refused.status_code == 409
        assert refused.json()["code"] == "wec_certificate_unset"
        assert "DFE_ENGINE_INGEST_WEC_CERT_FILE" in refused.json()["detail"]
        assert app.state.org_registry.ingest_credentials.get("hosts") is None

    @pytest.mark.parametrize(
        ("held", "wanted", "field"),
        [
            (_kerberos(), _kerberos("corp.acme.example"), "wec.kerberos.account"),
            (_certificate(), _certificate("srv1.acme.example"), "wec.names"),
        ],
    )
    def test_hosts_another_org_s_row_takes_are_refused_and_the_operator_told_whose(
        self, client, admin_headers, acme_admin, named, held, wanted, field
    ):
        assert _windows(client, admin_headers, held, "their-row", BETA).status_code == 201

        refused = _windows(client, admin_headers, wanted)

        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "wec_hosts_taken"
        assert refused.json()["errors"][0]["field"] == field
        assert "'their-row' in org 'beta'" in refused.json()["detail"]
        assert "their-row" not in _windows(client, acme_admin, wanted).text

    @pytest.mark.parametrize(
        ("wec", "body", "field"),
        [
            (_kerberos(), {"orgs": ["acme", "beta"]}, "orgs"),
            (_kerberos(), {"listeners": ["http"]}, "listeners"),
            (_kerberos(passwords_secret="hunter2-Tr0ub4dor"), {}, "passwords_secret"),
            ({**_kerberos(), "ca_files": [WINDOWS_CA]}, {}, "wec"),
            (_kerberos(account="svc\x07wec"), {}, "account"),
            ({**_certificate(), "ca_files": [f"/etc/../{WINDOWS_CA}"]}, {}, "ca_files"),
        ],
    )
    def test_a_row_the_receiver_would_not_load_is_422_and_repeats_no_password(
        self, client, app, admin_headers, named, wec, body, field
    ):
        refused = _windows(client, admin_headers, wec, **body)

        assert refused.status_code == 422, refused.text
        assert field in [part for e in refused.json()["errors"] for part in e["field"].split(".")]
        assert "hunter2" not in refused.text
        assert app.state.org_registry.ingest_credentials.get("hosts") is None

    def test_an_edit_keeps_it_and_neither_a_rotate_nor_a_token_is_possible(
        self, client, admin_headers, named
    ):
        created = _windows(client, admin_headers, _kerberos())
        fresh = {**admin_headers, "If-Match": created.headers["ETag"]}
        denying = {**_kerberos(), "denied": ["old.corp.acme.example"]}

        to_token = client.put(f"{BASE}/hosts", json={}, headers=fresh)
        rotated = client.post(f"{BASE}/hosts/rotate", headers=admin_headers)
        edited = client.put(f"{BASE}/hosts", json={"wec": denying}, headers=fresh)

        assert to_token.status_code == 409
        assert (rotated.status_code, rotated.json()["code"]) == (409, "no_token")
        assert edited.status_code == 200, edited.text
        assert edited.json()["wec"]["denied"] == ["old.corp.acme.example"]

    def test_a_failed_delete_says_its_hosts_are_still_accepted(
        self, client, app, admin_headers, named, monkeypatch
    ):
        created = _windows(client, admin_headers, _kerberos())

        def gone(*_, **__):
            raise credentials_api.RecordNotChangedError("the credential store went away")

        monkeypatch.setattr(app.state.org_registry.ingest_credentials, "delete", gone)
        failed = _delete(client, admin_headers, name="hosts", etag=created.headers["ETag"])

        assert failed.status_code == 503, failed.text
        assert "still accepted" in failed.json()["detail"]
        assert "token" not in failed.json()["detail"]

    def test_a_topic_the_broker_refuses_stores_nothing(
        self, client, app, admin_headers, named, monkeypatch
    ):
        refused = TopicEnsureResult(failed=[("dfe_receiver_wec_bookmarks", "no broker")])
        monkeypatch.setattr(credentials_api, "ensure_wec_bookmarks", lambda *_: refused)

        assert _windows(client, admin_headers, _kerberos()).status_code == 503
        assert app.state.org_registry.ingest_credentials.get("hosts") is None

        monkeypatch.setattr(credentials_api, "ensure_wec_bookmarks", lambda *_: TopicEnsureResult())
        created = _windows(client, admin_headers, _kerberos())
        monkeypatch.setattr(credentials_api, "ensure_wec_bookmarks", lambda *_: refused)
        denying = {**_kerberos(), "denied": ["old.corp.acme.example"]}
        edited = client.put(
            f"{BASE}/hosts",
            json={"wec": denying},
            headers={**admin_headers, "If-Match": created.headers["ETag"]},
        )
        assert edited.status_code == 503
        assert app.state.org_registry.ingest_credentials.get("hosts").wec.denied == []


SITES = "/api/v1/orgs/{org}/ingest-credentials/{name}"


def _writes(**orgs: list[str]) -> list[dict]:
    """A ``writes`` list, from each org and its sources."""
    return [{"org": org, "sources": sources} for org, sources in orgs.items()]


def _site(client, headers, name="north", org="acme", etag=None, query="", **body):
    """Create the site *name* with this ``relay`` and body, or change it where *etag* is given."""
    relay = {key: body.pop(key) for key in ("writes", "forwards") if key in body}
    return client.put(
        SITES.format(org=org, name=name) + query,
        json={"relay": relay, **body},
        headers={**headers, **(CREATE if etag is None else {"If-Match": etag})},
    )


def _fetched(sample_source: dict, name: str, **fetcher: str) -> dict:
    """The body of an okta source named *name*, with a schema where it has its own topic."""
    body = {**sample_source, "source": name, "fetcher": {"source_type": "okta", **fetcher}}
    del body["match"]
    if fetcher["topic"] == "own":
        body["schema_config"] = {
            "meta_schema": "meta/aws_cloudtrail",
            "meta_schema_version": "1.0.0",
        }
    return body


@pytest.fixture
def receiver(monkeypatch, tmp_path) -> Callable[..., None]:
    """Mount dfe-receiver's config contract, with its ``relay`` key as the call says."""
    return functools.partial(mount_receiver, monkeypatch, tmp_path / "contract")


@pytest.fixture
def okta_body(sample_source) -> dict:
    """The body acme-okta is made from."""
    return _fetched(sample_source, "acme-okta", topic="own", org="acme")


@pytest.fixture
def sources(
    client, app, admin_headers, api_settings, monkeypatch, orgs, sample_source, receiver
) -> None:
    """Two sources every org shares, fetchers of acme's, of beta's and of no org's, and org gamma.

    The mounted dfe-receiver contract reads ``relay``, whatever the host has mounted.
    """
    receiver("read")
    assert client.post("/api/v1/orgs", json={"name": "gamma"}, headers=admin_headers).is_success
    monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: api_settings)
    api_settings.transport.bus_present = True
    api_settings.transport.default = "bus"
    bodies = [
        {**sample_source, "source": name, "match": {**sample_source["match"], "value": name}}
        for name in ("dns", "proxy")
    ]
    for name, fetcher in {
        "acme-okta": {"topic": "own", "org": "acme"},
        "acme-main": {"topic": "main", "org": "acme"},
        "beta-okta": {"topic": "own", "org": "beta"},
        "home-okta": {"topic": "own"},
    }.items():
        bodies.append(_fetched(sample_source, name, **fetcher))
    for body in bodies:
        resp = client.post("/api/v1/sources", json=body, headers=admin_headers)
        assert resp.status_code == 201, resp.text


def _held_listeners(monkeypatch, app) -> set[str]:
    """Every listener a write from here on closes before it stops listing it."""
    store = app.state.org_registry.token_listeners
    real = store.hold
    held: set[str] = set()

    def hold(listeners):
        held.update(listeners)
        return real(listeners)

    monkeypatch.setattr(store, "hold", hold)
    return held


class TestARelayCredential:
    """A remote site's credential, which an operator alone sees and writes."""

    def test_disabling_the_one_org_a_site_writes_closes_its_listeners(
        self, client, app, admin_headers, sources, monkeypatch
    ):
        made = _site(client, admin_headers, writes=_writes(beta=["dns"]))
        assert made.status_code == 201, made.text
        held = _held_listeners(monkeypatch, app)

        off = {"enabled": False}
        resp = client.put("/api/v1/orgs/beta", json=off, headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert held == {"http"}
        assert made.json()["token"] not in _bearer(app, "http")

    def test_an_edit_leaving_a_site_nothing_to_write_takes_its_token_off_first(
        self, client, app, admin_headers, sources, monkeypatch
    ):
        made = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        assert made.status_code == 201, made.text
        off = {"enabled": False}
        assert client.put("/api/v1/orgs/beta", json=off, headers=admin_headers).is_success
        held = _held_listeners(monkeypatch, app)
        _bearer_secrets_refuse(monkeypatch, app)

        etag = made.headers["ETag"]
        resp = _site(client, admin_headers, etag=etag, writes=_writes(beta=["dns"]))

        assert resp.status_code == 503, resp.text
        assert held == {"http"}
        stored = _record(app, "north")
        assert [entry.org for entry in present(present(stored).relay).writes] == ["acme"]

    def test_a_site_is_checked_off_the_event_loop(
        self, client, admin_headers, sources, monkeypatch
    ):
        real = Tenancy.read
        on_loop: list[bool] = []

        def read(registry):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop.append(False)
            else:
                on_loop.append(True)
            return real(registry)

        monkeypatch.setattr(Tenancy, "read", read)
        resp = _site(client, admin_headers, query="?dry_run=true", writes=_writes(acme=["dns"]))

        assert resp.status_code == 200, resp.text
        assert on_loop == [False]

    @pytest.mark.parametrize("deployed", [True, False], ids=["receiver", "no-receiver"])
    @pytest.mark.parametrize("site", [True, False], ids=["site", "sender"])
    def test_a_create_says_when_no_receiver_has_it_and_the_next_one_deployed_gets_it(
        self, client, app, admin_headers, sources, tmp_path, site, deployed
    ):
        gc = _wire(app, tmp_path)
        if not deployed:
            gone = client.delete(RECEIVER_APP, headers=admin_headers)
            assert gone.status_code == 200, gone.text

        if site:
            made = _site(client, admin_headers, "north", writes=_writes(acme=["dns"]))
        else:
            made = _create(client, admin_headers, "north", listeners=["http"])

        assert made.status_code == 201, made.text
        assert made.json()["token"]
        if deployed:
            assert made.json()["apps_sync_error"] is None
        else:
            assert "No receiver has this credential yet" in made.json()["apps_sync_error"]
            assert not any("dfe-receiver" in line for line in made.json()["apps_synced"])
            again = client.post(
                "/api/v1/apps/dfe-receiver/instances",
                json={"instance": "main"},
                headers=admin_headers,
            )
            assert again.status_code == 200, again.text
            # The pass the engine's timer runs.
            outcome = client.portal.call(sources_api.converge_merged_deploys, app)
            assert outcome.drift == ["dfe-receiver/main: sync routing"]
        config = gc.get("helmvars", RECEIVER_OVERLAY)["config"]
        assert list(config["ingest_bindings"]["credentials"]) == ["north"]
        assert _bearer(app, "http") == f"north:{made.json()['token']}\n"

    def test_an_operator_makes_reads_changes_and_deletes_one(
        self, client, app, admin_headers, sources, tmp_path
    ):
        gc = _wire(app, tmp_path)

        def bound() -> dict:
            return gc.get("helmvars", RECEIVER_OVERLAY)["config"]["ingest_bindings"]["credentials"]

        relay = {"writes": _writes(acme=["dns", "acme-okta"], beta=["dns"]), "forwards": []}

        made = _site(client, admin_headers, writes=relay["writes"])
        assert made.status_code == 201, made.text
        assert made.json()["relay"] == relay
        assert (made.json()["orgs"], made.json()["default_org"]) == ([], "")
        assert made.json()["listeners"] == ["http"]
        assert _bearer(app, "http") == f"north:{made.json()['token']}\n"
        assert bound() == {
            "north": {
                "relay": {
                    "writes": [
                        {"org": "acme-prod", "sources": ["dns", "acme-okta"]},
                        {"org": "acme-dev", "sources": ["dns", "acme-okta"]},
                        {"org": "beta", "sources": ["dns"]},
                    ],
                    "forwards": [],
                }
            }
        }

        url = SITES.format(org="acme", name="north")
        read = client.get(url, headers=admin_headers)
        listed = client.get(BASE, headers=admin_headers)
        assert read.json()["relay"] == listed.json()["items"][0]["relay"] == relay
        assert read.headers["ETag"] == made.headers["ETag"]

        changed = _site(
            client,
            admin_headers,
            etag=read.headers["ETag"],
            writes=_writes(beta=["proxy"]),
        )
        assert changed.status_code == 200, changed.text
        assert bound()["north"]["relay"]["writes"] == [{"org": "beta", "sources": ["proxy"]}]
        assert _bearer(app, "http") == f"north:{made.json()['token']}\n"

        deleted = _delete(client, admin_headers, "north", changed.headers["ETag"])
        assert deleted.status_code == 200, deleted.text
        assert bound() == {}
        assert _bearer(app, "http") == "\n"
        # Neither is the engine's to take back once a site is gone.
        config = gc.get("helmvars", RECEIVER_OVERLAY)["config"]
        assert get_path(config, "routing.dlq.file_durable") is True
        assert get_path(config, "server.acknowledgements.enabled") is True

    @pytest.mark.parametrize("query", ["", "?dry_run=true"], ids=["real", "dry-run"])
    def test_to_an_org_admin_there_is_none(
        self, client, app, admin_headers, acme_admin, sources, query
    ):
        made = _site(client, admin_headers, writes=_writes(acme=["dns"], beta=["dns"]))
        etag = made.headers["ETag"]
        url = SITES.format(org="acme", name="north")
        matched = {**acme_admin, "If-Match": etag}
        token = _stored_tokens(app, "north")

        refused = [
            client.get(url, headers=acme_admin),
            _site(client, acme_admin, etag=etag, query=query, writes=_writes(acme=["dns"])),
            _site(client, acme_admin, "other", query=query, writes=_writes(acme=["dns"])),
            _delete(client, acme_admin, "north", etag, query),
            client.post(f"{url}/rotate{query}", headers=matched),
            _keep(client, matched, query.replace("?", "&"), url),
            _end(client, matched, query.replace("?", "&"), url, token="any"),
        ]
        listed = client.get(BASE, headers=acme_admin)
        plain = client.put(f"{url}{query}", json={}, headers=matched)
        plain_absent = client.put(f"{BASE}/other{query}", json={}, headers=matched)
        taken = client.put(f"{url}{query}", json={}, headers={**acme_admin, **CREATE})

        assert [resp.status_code for resp in refused] == [404] * 7, [r.text for r in refused]
        assert listed.json()["items"] == []
        assert plain.status_code == plain_absent.status_code == 412
        assert "ETag" not in plain.headers
        assert (taken.status_code, taken.json()["code"]) == (409, "credential_id_taken")
        for resp in (*refused, listed, plain, taken):
            assert "beta" not in resp.text
            assert "relay" not in resp.text
        assert client.get(url, headers=admin_headers).headers["ETag"] == etag
        assert _stored_tokens(app, "north") == token

    def test_a_caller_who_reads_one_org_is_shown_no_site(
        self, client, app, api_settings, admin_headers, sources
    ):
        _site(client, admin_headers, writes=_writes(acme=["dns"]))
        tenant = _reads_acme_alone(app, api_settings)

        listeners = tenant.get(LISTENERS)
        opened = tenant.post(f"{LISTENERS}/http/open")

        assert tenant.get(SITES.format(org="acme", name="north")).status_code == 404
        assert listeners.status_code == 200, listeners.text
        assert opened.status_code == 409, opened.text
        assert "1 you can't read" in opened.text
        for resp in (listeners, opened):
            assert "north" not in resp.text

    def test_a_caller_who_may_not_list_a_site_reads_no_binding_of_it(
        self, client, app, admin_headers, api_settings, sources, tmp_path
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers)
        _site(client, admin_headers, writes=_writes(acme=["dns"]))
        define_role(app, "acme_reader", ["org:read", "helmvars:read"], scoped=True)
        tenant = caller_in_group(
            app, api_settings, "tenant", roles=["acme_reader"], org_ids=["acme"]
        )
        vars_of = f"{RECEIVER_OVERLAY}/vars?page_size=200"

        for url in (
            f"{RECEIVER_APP}/routing",
            f"{RECEIVER_APP}/values",
            f"{RECEIVER_APP}/config",
            f"/api/v1/helm/files/{vars_of}",
            f"/api/v1/gitops/classes/helmvars/resources/{vars_of}",
        ):
            operator = client.get(url, headers=admin_headers)
            scoped = tenant.get(url)
            assert (operator.status_code, scoped.status_code) == (200, 200), scoped.text
            assert "north" in operator.text, url
            assert "north" not in scoped.text, url
            assert "agents" in scoped.text, url

    def test_nor_any_site_whose_signed_files_dfe_fetcher_reads(
        self, client, app, admin_headers, api_settings, tmp_path
    ):
        gc = _wire(app, tmp_path)
        overlay = FETCHER_OVERLAY
        gc.put("helmvars", overlay, _fetcher_overlay("north"), "test", message="test: deploy")
        engineer = _engineer(app, api_settings)
        app_url = "/api/v1/apps/dfe-fetcher/main"
        vars_url = f"/api/v1/helm/files/{overlay}/vars"

        def answers(caller, headers):
            stale = {**headers, "If-Match": "0" * 40}
            level = f"{vars_url}/config.logging.level"
            return {
                "values": caller.get(f"{app_url}/values", headers=headers),
                "config": caller.get(f"{app_url}/config", headers=headers),
                "vars": caller.get(f"{vars_url}?page_size=200", headers=headers),
                "stale": caller.put(level, json={"value": "debug"}, headers=stale),
            }

        shown, narrowed = answers(client, admin_headers), answers(engineer, {})
        for read, resp in narrowed.items():
            assert resp.status_code == shown[read].status_code == (409 if read == "stale" else 200)
            assert "north" in shown[read].text.lower(), read
            assert "north" not in resp.text.lower(), read
            assert "/landing" in resp.text, read

    def test_nor_a_mapping_that_held_nothing_else(
        self, client, app, admin_headers, api_settings, tmp_path
    ):
        gc = _wire(app, tmp_path)
        engineer = _engineer(app, api_settings)
        # A mapping stored empty stays.
        bare = _fetcher_overlay("") | {"resources": {}}
        signed = {"signed_files": {"sites": {"north": {}}}}
        env = {"DFE_FETCHER_SIGNED_FILES__SITES__NORTH": "{}"}
        sites = bare | {"config": signed, "configOverrides": signed, "extraEnv": env}

        shown = []
        for doc in (bare, sites):
            gc.put("helmvars", FETCHER_OVERLAY, doc, "test", message="test: deploy")
            resp = engineer.get("/api/v1/apps/dfe-fetcher/main/values")
            assert resp.status_code == 200, resp.text
            shown.append(resp.json()["values"])

        assert shown == [bare, bare]

    def test_nor_a_write_of_one_or_an_action_that_sets_one(
        self, client, app, admin_headers, api_settings, tmp_path
    ):
        gc = _wire(app, tmp_path)
        gc.put("helmvars", FETCHER_OVERLAY, _fetcher_overlay(""), "test", message="test: deploy")
        engineer = _engineer(app, api_settings)
        sites = "config.signed_files.sites"
        var = f"/api/v1/helm/files/{FETCHER_OVERLAY}/vars/{sites}.north"
        key = {"$param": "key"}
        enum = {"type": "enum", "values": ["/north.pub", "/north.pem"], "default": "/north.pub"}
        branches = {"$param": "key", "map": {"/north.pub": {"north": {}}, "/north.pem": {}}}
        changes = {
            "literal": ({}, f"{sites}.north", {}),
            "whole": ({}, "config", {"signed_files": {"sites": {"north": {"writes": 1}}}}),
            "bare": ({"key": enum}, f"{sites}.north.public_keys_file", key),
            "mapped": ({"key": enum}, sites, branches),
        }

        with _logged() as lines:
            written = [
                client.put(var, json={"value": {}}, headers=admin_headers),
                client.delete(var, headers=admin_headers),
            ]
        for name, (params, path, value) in changes.items():
            change = {"cls": "helmvars", "name": FETCHER_OVERLAY, "path": path, "value": value}
            body = {"name": name, "params": params, "changes": [change]}
            actions = "/api/v1/governance/admin/actions"
            written.append(client.post(actions, json=body, headers=admin_headers))
        # Its change names no class, so the definition doesn't load.
        broken = {"name": "broken", "changes": [{"path": f"{sites}.north", "value": {}}]}
        gc.put("actions", "broken", broken, "test", message="test: define")

        assert [resp.is_success for resp in written] == [True] * 6, [r.text for r in written]
        audited = [line for line in lines if "resource.helmvars.updated" in line]
        assert len(audited) == 2, lines
        assert "north" not in "".join(audited)
        classes = "/api/v1/gitops/classes"
        reads = {
            "/api/v1/gitops/log": False,
            "/api/v1/apps/dfe-fetcher/main/history": False,
        }
        unloadable = f"{classes}/actions/resources/broken/vars"
        for name in changes:
            reads[f"/api/v1/governance/actions/{name}"] = True
            reads[f"{classes}/actions/resources/{name}/vars"] = True
        for url, operator_sees in reads.items():
            shown = client.get(url, headers=admin_headers)
            resp = engineer.get(url)
            assert (shown.status_code, resp.status_code) == (200, 200), (url, resp.text)
            assert ("north" in shown.text) is operator_sees, (url, shown.text)
            assert "north" not in resp.text, (url, resp.text)
            assert "signed_files" not in resp.text, (url, resp.text)
        for caller in (client, engineer):
            headers = admin_headers if caller is client else None
            resp = caller.get(unloadable, headers=headers)
            assert resp.status_code == 409, resp.text
            assert "north" not in resp.text, resp.text
            assert "signed_files" not in resp.text, resp.text

    @pytest.mark.parametrize(
        ("overlay", "path", "value", "removable"),
        [
            (FETCHER_OVERLAY, "config", {}, True),
            (FETCHER_OVERLAY, "config.signed_files", {"path": "/landing"}, True),
            (FETCHER_OVERLAY, "config.signed_files.sites", {}, True),
            (FETCHER_OVERLAY, "config.signed_files.sites.north.public_keys_file", "/keys", True),
            (FETCHER_OVERLAY, "config.signed_files.sites.north.token", contract.REDACTED, True),
            (FETCHER_OVERLAY, "configOverrides.signed_files.sites", {}, True),
            (FETCHER_OVERLAY, "extraEnv", {}, True),
            (FETCHER_OVERLAY, "extraEnv.DFE_FETCHER_SIGNED_FILES", "{}", True),
            (FETCHER_OVERLAY, "extraEnv.dfe_fetcher__signed_files__sites", "{}", True),
            (FETCHER_OVERLAY, "extraEnv.LANG", "C\nDFE_FETCHER_SIGNED_FILES__SITES={}", False),
            (FETCHER_OVERLAY, "deploy.service", "dfe-loader", False),
            (FETCHER_OVERLAY, "deploy", {"service": "dfe-loader", "instance": "main"}, False),
            ("other-values", "deploy.service", "dfe-fetcher", False),
            ("feeds-values", "config", {}, True),
            ("other-values", "config", {"signed_files": {"sites": {}}}, False),
            ("other-values", "extraEnv", {"DFE_FETCHER_SIGNED_FILES__SITES": "{}"}, False),
        ],
    )
    def test_only_a_caller_with_system_scope_writes_the_sites_dfe_fetcher_reads(
        self, client, app, admin_headers, api_settings, tmp_path, overlay, path, value, removable
    ):
        gc = _wire(app, tmp_path)
        engineer = _engineer(app, api_settings)
        service = "dfe-loader" if overlay == "other-values" else "dfe-fetcher"
        change = {"cls": "helmvars", "name": overlay, "path": path}
        define = {"name": "mine", "changes": [{**change, "value": value}]}
        branches = {"$param": "to", "map": {"on": value, "off": "off"}}
        branched = {
            "name": "mine",
            "params": {"to": {"type": "enum", "values": ["off", "on"], "default": "off"}},
            "changes": [{**change, "value": branches}],
        }
        gc.put("actions", "stored", {**define, "name": "stored"}, "test", message="test: define")

        def answers(caller, headers):
            actions = "/api/v1/governance/admin/actions"
            invoke = "/api/v1/governance/actions/stored/invoke"
            var = f"/api/v1/helm/files/{overlay}/vars/{path}"
            config = "/api/v1/apps/dfe-fetcher/main/config"
            send = functools.partial(caller.request, headers=headers)
            found = {
                "define": send("POST", actions, json=define),
                "define a branch": send("POST", actions, json=branched),
                "validate": send("POST", f"{actions}/validate", json=define),
                "validate a branch": send("POST", f"{actions}/validate", json=branched),
                "preview": send("POST", invoke, params={"dry_run": True}),
                "invoke": send("POST", invoke),
                "set var": send("PUT", var, json={"value": value}),
            }
            if removable:
                found["revert var"] = send("DELETE", var)
            if overlay == FETCHER_OVERLAY:
                found["set config"] = send("PUT", config, json={"changes": {path: value}})
                found["create"] = send(
                    "POST",
                    "/api/v1/apps/dfe-fetcher/instances",
                    json={"instance": "extra", "values": {path: value}},
                )
                if removable:
                    found["clear config"] = send("DELETE", config, params={"path": path})
            return found

        told = {}
        rule = "takes system scope: only a caller with org:read over every org"
        for site in ("", "north"):
            doc = _fetcher_overlay(site, service)
            gc.put("helmvars", overlay, doc, "test", message="test: deploy")
            head = gc.head_revision()
            refused = answers(engineer, {})
            assert gc.head_revision() == head
            for route, resp in refused.items():
                assert rule in resp.text, (route, resp.text)
                body = resp.json()
                if route.startswith("validate"):
                    assert (resp.status_code, body["valid"], body["diff"]) == (200, False, [])
                    told.setdefault(route, []).append(body["errors"])
                    continue
                ran = route in ("preview", "invoke")
                expected = (422, "invalid_document") if ran else (409, "setting_refused")
                assert (resp.status_code, body["code"]) == expected, (route, resp.text)
                told.setdefault(route, []).append(body["detail"])
        for route, (without, held) in told.items():
            assert without == held, route
            assert "north" not in str(held), route

        allowed = answers(client, admin_headers)
        for route, resp in allowed.items():
            assert "system scope" not in resp.text, (route, resp.text)
        # A mask with nothing stored under it is refused whoever sends it.
        written = allowed["set var"]
        assert written.is_success is (value != contract.REDACTED), written.text

    def test_validating_an_action_with_no_deploy_repo_is_503(self, client, app, api_settings):
        app.state.gitcrud = None
        change = {"cls": "helmvars", "name": "feeds-values", "path": "config", "value": {}}

        resp = _engineer(app, api_settings).post(
            "/api/v1/governance/admin/actions/validate", json={"name": "mine", "changes": [change]}
        )

        assert (resp.status_code, resp.json()["code"]) == (503, "not_configured"), resp.text

    def test_a_setting_beside_them_takes_the_overlay_grant_alone(
        self, client, app, admin_headers, api_settings, tmp_path
    ):
        gc = _wire(app, tmp_path)
        doc = _fetcher_overlay("north")
        gc.put("helmvars", FETCHER_OVERLAY, doc, "test", message="test: deploy")
        engineer = _engineer(app, api_settings)
        config = "/api/v1/apps/dfe-fetcher/main/config"
        var = f"/api/v1/helm/files/{FETCHER_OVERLAY}/vars"
        actions = "/api/v1/governance"
        beside = {
            "cls": "helmvars",
            "name": FETCHER_OVERLAY,
            "path": "config.signed_files.interval_secs",
            "value": 30,
        }
        env_path = "extraEnv.DFE_FETCHER_SIGNED_FILES__PATH"
        south = f"{var}/config.signed_files.sites.south"

        landed = [
            engineer.put(config, json={"changes": {"config.signed_files.enabled": True}}),
            engineer.put(f"{var}/config.signed_files.path", json={"value": "/files"}),
            engineer.put(f"{var}/{env_path}", json={"value": "/files"}),
            engineer.post(f"{actions}/admin/actions", json={"name": "beside", "changes": [beside]}),
            engineer.post(f"{actions}/actions/beside/invoke"),
            engineer.delete(config, params={"path": env_path}),
            client.put(south, json={"value": {}}, headers=admin_headers),
        ]

        assert [r.is_success for r in landed] == [True] * 7, [r.text for r in landed]
        assert gc.get("helmvars", FETCHER_OVERLAY)["config"]["signed_files"] == {
            "enabled": True,
            "path": "/files",
            "interval_secs": 30,
            "sites": {**doc["config"]["signed_files"]["sites"], "south": {}},
        }

    def test_nor_is_a_caller_who_may_not_list_one_answered_with_it(
        self, client, app, admin_headers, api_settings, sources, tmp_path
    ):
        _wire(app, tmp_path)
        _create(client, admin_headers)
        _site(client, admin_headers, writes=_writes(acme=["dns"]))
        define_role(app, "engineer", ["helmvars:*", "governance:*"], scoped=False)
        engineer = caller_in_group(
            app, api_settings, "engineer-without-orgs", roles=["engineer"], org_ids=[]
        )
        change = {
            "cls": "helmvars",
            "name": RECEIVER_OVERLAY,
            "path": "config.ingest_bindings",
            "value": {"credentials": {}},
        }

        stale = engineer.put(
            f"/api/v1/helm/files/{RECEIVER_OVERLAY}/vars/config.logging.level",
            json={"value": "debug"},
            headers={"If-Match": "0" * 40},
        )
        checked = engineer.post(
            "/api/v1/governance/admin/actions/validate",
            json={"name": "unbind", "changes": [change]},
        )

        assert stale.status_code == 409, stale.text
        assert checked.status_code == 200, checked.text
        assert "agents" in stale.text
        assert "agents" in checked.text
        assert "north" not in stale.text + checked.text

    @pytest.mark.parametrize(
        ("body", "field", "told"),
        [
            ({"writes": _writes(gone=["dns"])}, "relay.writes.0.org", "'gone' is not a registered"),
            (
                {"writes": _writes(acme=["dns", "gone"])},
                "relay.writes.0.sources.1",
                "'gone' is not a source",
            ),
            (
                {"writes": _writes(beta=["dns"], acme=["beta-okta"])},
                "relay.writes.1.sources.0",
                "source 'beta-okta' belongs to another org than 'acme'",
            ),
            (
                {"writes": _writes(acme=["home-okta"])},
                "relay.writes.0.sources.0",
                "source 'home-okta' belongs to another org than 'acme'",
            ),
            (
                {"writes": _writes(acme=["acme-main"])},
                "relay.writes.0.sources.0",
                "source 'acme-main' lands its records as 'main'",
            ),
            ({"writes": _writes(acme=["dns"]), "orgs": ["acme"]}, "orgs", "takes none"),
            ({"writes": _writes(acme=["dns"]), "default_org": "acme"}, "default_org", "takes none"),
            (
                {"writes": _writes(acme=["dns"]), "wec": _kerberos()},
                "wec",
                "takes none",
            ),
            (
                {"writes": _writes(acme=["dns"]), "listeners": ["http", "grpc"]},
                "listeners.1",
                "'grpc' takes no relay",
            ),
            (
                {"writes": _writes(acme=["dns"]), "listeners": ["splunk_hec"]},
                "listeners.0",
                "'splunk_hec' takes no relay",
            ),
            (
                {"writes": _writes(acme=["dns"]), "listeners": ["http", "otlp", "prometheus_rw"]},
                "listeners.2",
                "'prometheus_rw' takes no relay",
            ),
            (
                {"writes": _writes(acme=["dns"]), "listeners": ["http", "http"]},
                "listeners.1",
                "'http' is listed twice",
            ),
            ({"writes": _writes(acme=["dns", "dns"])}, "relay", "listed twice: acme/dns"),
            ({"writes": [], "forwards": []}, "relay", "needs an org to write to"),
            ({"forwards": ["north"]}, "relay.forwards", "'north' is this credential's own site"),
            ({"forwards": ["gone"]}, "relay.forwards", "'gone' is not a relay credential"),
            ({"forwards": ["agents"]}, "relay.forwards", "'agents' is not a relay credential"),
        ],
    )
    def test_a_block_the_receiver_could_not_hold_is_422(
        self, client, app, admin_headers, sources, body, field, told
    ):
        _create(client, admin_headers)

        resp = _site(client, admin_headers, **body)

        assert resp.status_code == 422, resp.text
        assert any(
            error["field"].startswith(field) and told in error["detail"]
            for error in resp.json()["errors"]
        ), resp.text
        assert _stored_tokens(app, "north") == []

    @pytest.mark.parametrize("listeners", [["otlp"], ["http", "otlp"]])
    def test_a_site_signs_in_on_the_listeners_it_names(
        self, client, app, admin_headers, sources, tmp_path, listeners
    ):
        gc = _wire(app, tmp_path)

        made = _site(client, admin_headers, listeners=listeners, writes=_writes(acme=["dns"]))

        assert made.status_code == 201, made.text
        assert made.json()["listeners"] == listeners
        line = f"north:{made.json()['token']}\n"
        assert _bearer(app, "otlp") == line
        assert _bearer(app, "http") == (line if "http" in listeners else "\n")
        config = gc.get("helmvars", RECEIVER_OVERLAY)["config"]
        assert config["otlp"]["auth"]["mode"] == "bearer"
        assert get_path(config, "otlp.acknowledgements.enabled") is True
        assert get_path(config, "server.acknowledgements.enabled") is True

    def test_a_source_fetched_for_no_org_is_your_org_s(self, client, admin_headers, sources):
        assert _name_your_org(client, admin_headers, "acme").status_code < 300

        assert _site(client, admin_headers, writes=_writes(acme=["home-okta"])).status_code == 201
        other = _site(client, admin_headers, "south", writes=_writes(beta=["home-okta"]))
        assert other.status_code == 422, other.text

    def test_a_loop_is_refused_and_a_forwarded_site_kept(self, client, admin_headers, sources):
        north = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        _site(client, admin_headers, "south", org="beta", forwards=["north"])
        far = _site(client, admin_headers, "far", forwards=["south"])
        assert far.status_code == 201, far.text

        for query in ("", "?dry_run=true"):
            looped = _site(
                client, admin_headers, etag=north.headers["ETag"], query=query, forwards=["far"]
            )
            assert looped.status_code == 422, looped.text
            assert "'far' forwards back to 'north'" in looped.text
            kept = _delete(client, admin_headers, "north", north.headers["ETag"], query)
            assert (kept.status_code, kept.json()["code"]) == (409, "site_forwarded")
            assert "'south'" in kept.text
        owner = client.delete("/api/v1/orgs/acme", headers=admin_headers)
        assert (owner.status_code, owner.json()["code"]) == (409, "org_bound")
        assert _delete(client, admin_headers, "far", far.headers["ETag"]).status_code == 200

    @pytest.mark.parametrize("was", ["site", "plain"])
    def test_one_kind_never_turns_into_the_other(self, client, admin_headers, sources, was):
        if was == "site":
            made = _site(client, admin_headers, writes=_writes(acme=["dns"]))
            body = {}
        else:
            made = _create(client, admin_headers, "north")
            body = {"relay": {"writes": _writes(acme=["dns"])}}

        resp = client.put(
            f"{BASE}/north", json=body, headers={**admin_headers, "If-Match": made.headers["ETag"]}
        )

        assert (resp.status_code, resp.json()["code"]) == (409, "conflict"), resp.text
        kept = client.get(f"{BASE}/north", headers=admin_headers)
        assert kept.headers["ETag"] == made.headers["ETag"]

    def test_a_write_that_lands_first_is_checked_again(
        self, client, app, admin_headers, sources, replica_b, monkeypatch
    ):
        north = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        south = _site(client, admin_headers, "south", writes=_writes(acme=["dns"]))

        def south_forwards_north() -> None:
            resp = _site(
                replica_b, admin_headers, "south", etag=south.headers["ETag"], forwards=["north"]
            )
            assert resp.status_code == 200, resp.text

        _first_write_lands_before(monkeypatch, app, "put", south_forwards_north)
        looped = _site(client, admin_headers, etag=north.headers["ETag"], forwards=["south"])
        assert looped.status_code == 422, looped.text
        assert "'south' forwards back to 'north'" in looped.text

        far = _site(client, admin_headers, "far", writes=_writes(acme=["dns"]))
        _first_write_lands_before(
            monkeypatch,
            app,
            "delete",
            lambda: _site(replica_b, admin_headers, "near", forwards=["far"]),
        )
        kept = _delete(client, admin_headers, "far", far.headers["ETag"])
        assert (kept.status_code, kept.json()["code"]) == (409, "site_forwarded"), kept.text

        _first_write_lands_before(
            monkeypatch,
            app,
            "put",
            lambda: replica_b.delete("/api/v1/orgs/gamma", headers=admin_headers),
        )
        gone = _site(client, admin_headers, "late", writes=_writes(gamma=["dns"]))
        assert (gone.status_code, gone.json()["code"]) == (409, "conflict"), gone.text
        assert _stored_tokens(app, "late") == []

    def test_a_plain_one_replaced_by_a_site_reads_as_gone_to_its_org_admin(
        self, client, app, admin_headers, acme_admin, sources, replica_b, monkeypatch
    ):
        plain = _create(client, admin_headers, "north", listeners=["http"])

        def a_site_takes_the_id() -> None:
            _delete(replica_b, admin_headers, "north")
            made = _site(replica_b, admin_headers, writes=_writes(beta=["dns"]))
            assert made.status_code == 201, made.text

        _first_write_lands_before(monkeypatch, app, "put", a_site_takes_the_id)
        lost = client.put(
            f"{BASE}/north",
            json={"listeners": ["http"]},
            headers={**acme_admin, "If-Match": plain.headers["ETag"]},
        )
        absent = client.put(
            f"{BASE}/other",
            json={"listeners": ["http"]},
            headers={**acme_admin, "If-Match": plain.headers["ETag"]},
        )

        assert lost.status_code == absent.status_code == 412, lost.text
        assert lost.json()["code"] == absent.json()["code"]
        assert "ETag" not in lost.headers

    @pytest.mark.parametrize(
        ("caller", "status", "code"),
        [("admin_headers", 412, None), ("acme_admin", 409, "credential_id_taken")],
        ids=["operator", "org-admin"],
    )
    def test_a_create_that_loses_to_a_site_answers_what_its_caller_may_see(
        self,
        client,
        app,
        admin_headers,
        sources,
        replica_b,
        monkeypatch,
        request,
        caller,
        status,
        code,
    ):
        headers = request.getfixturevalue(caller)
        _close(client, admin_headers)

        def a_site_takes_the_id() -> None:
            made = _site(replica_b, admin_headers, writes=_writes(acme=["dns"]))
            assert made.status_code == 201, made.text

        _first_write_lands_before(monkeypatch, app, "put", a_site_takes_the_id)
        lost = client.put(
            f"{BASE}/north", json={"listeners": ["http"]}, headers={**headers, **CREATE}
        )

        assert lost.status_code == status, lost.text
        if code is not None:
            assert lost.json()["code"] == code

    def test_a_name_no_source_can_have_is_422(
        self, client, app, admin_headers, sources, tmp_path, monkeypatch
    ):
        kept = SourceRegistry(crud=_wire(app, tmp_path))
        monkeypatch.setitem(_registries, "source", kept)

        resp = _site(client, admin_headers, writes=_writes(acme=["bad/name"]))

        assert resp.status_code == 422, resp.text
        assert [e["field"] for e in resp.json()["errors"]] == ["relay.writes.0.sources.0"]

    def test_a_site_left_with_no_org_loses_its_binding_and_token(
        self, client, app, admin_headers, sources, tmp_path
    ):
        gc = _wire(app, tmp_path)
        made = _site(client, admin_headers, writes=_writes(gamma=["dns"]))

        resp = client.put("/api/v1/orgs/gamma", json={"enabled": False}, headers=admin_headers)

        assert resp.status_code < 300, resp.text
        assert made.json()["token"] not in _bearer(app, "http")
        bindings = gc.get("helmvars", RECEIVER_OVERLAY)["config"]["ingest_bindings"]
        assert bindings == {"credentials": {}}


@pytest.fixture(params=["directory", "gitcrud"])
def kept_in(request, client, app, orgs, monkeypatch, tmp_path) -> str:
    """Keep the sources in a directory, then in a deploy repo."""
    if request.param == "gitcrud":
        monkeypatch.setitem(_registries, "source", SourceRegistry(crud=_wire(app, tmp_path)))
    return request.param


@pytest.fixture
def written(kept_in, client, admin_headers, sources) -> None:
    """Site north writes dns and acme-okta to acme."""
    made = _site(client, admin_headers, writes=_writes(acme=["dns", "acme-okta"]))
    assert made.status_code == 201, made.text


def _edit_source(client, headers, name: str, body: dict, **changes):
    """PUT *changes* over the *body* the source was made from."""
    return client.put(f"/api/v1/sources/{name}", json={**body, **changes}, headers=headers)


def _stored_source(client, headers, name: str) -> dict:
    return client.get(f"/api/v1/sources/{name}", headers=headers).json()


_OKTA = {"source_type": "okta", "topic": "own", "org": "acme"}

SOURCE_CHANGES = pytest.mark.parametrize(
    ("name", "change"),
    [
        ("dns", lambda c, h, _body: c.delete("/api/v1/sources/dns", headers=h)),
        (
            "acme-okta",
            lambda c, h, body: _edit_source(
                c, h, "acme-okta", body, fetcher={**_OKTA, "org": "beta"}
            ),
        ),
        (
            "acme-okta",
            lambda c, h, body: _edit_source(
                c, h, "acme-okta", body, fetcher={**_OKTA, "topic": "main"}
            ),
        ),
    ],
    ids=["delete", "org-move", "landing-label"],
)


class TestASourceASiteWrites:
    """A source in a site's ``writes`` can't be changed so that the site can't write it."""

    @SOURCE_CHANGES
    def test_a_change_that_would_stop_the_site_is_409(
        self, client, admin_headers, written, okta_body, name, change
    ):
        before = _stored_source(client, admin_headers, name)

        resp = change(client, admin_headers, okta_body)

        assert (resp.status_code, resp.json()["code"]) == (409, "source_bound"), resp.text
        assert "Sites that write it: 'north'" in resp.json()["detail"]
        assert _stored_source(client, admin_headers, name) == before

    @pytest.mark.parametrize(
        "write",
        [
            lambda gc, doc: gc.put("sources", "dns", {**doc, "source": "dns2"}, "test"),
            lambda gc, _doc: gc.set_key("sources", "dns", "source", "dns2", "test"),
            lambda gc, doc: gc.put_many(
                [("sources", "dns", {**doc, "source": "dns2"})], "test", "test: rename"
            ),
            lambda gc, _doc: gc.delete("sources", "dns", "test"),
        ],
        ids=["put", "set-key", "put-many", "delete"],
    )
    @pytest.mark.parametrize("kept_in", ["gitcrud"], indirect=True)
    def test_the_deploy_repo_refuses_each_of_its_writers(self, app, written, write):
        gc = app.state.gitcrud
        doc = gc.get("sources", "dns")

        with pytest.raises(SourceBoundError):
            write(gc, doc)

        assert gc.get("sources", "dns") == doc

    @pytest.mark.parametrize(
        ("permissions", "scoped", "code"),
        [
            (["source:*"], False, "setting_refused"),
            (["source:*", "org:read"], True, "setting_refused"),
            (["source:*", "org:read"], False, "source_bound"),
        ],
        ids=["no-org-read", "org-read-on-its-own-org", "org-read-on-every-org"],
    )
    def test_the_reason_goes_to_a_caller_who_lists_every_site(
        self, client, app, admin_headers, api_settings, relabelled, permissions, scoped, code
    ):
        define_role(app, "source_editor", permissions, scoped=scoped)
        editor = caller_in_group(
            app, api_settings, "editor", roles=["source_editor"], org_ids=["acme"]
        )
        moved = {"source": "acme-okta", "version": "2.0.0"}

        single = [
            editor.delete("/api/v1/sources/dns"),
            editor.post("/api/v1/sources/acme-okta/deploy", params={"version": "2.0.0"}),
        ]
        bulk = [
            editor.post("/api/v1/sources/bulk", json=body)
            for body in (
                {"action": "delete", "sources": ["dns"]},
                {"action": "deploy", "sources": [moved]},
            )
        ]

        assert [(r.status_code, r.json()["code"]) for r in single] == [(409, code)] * 2
        rows = [row for resp in bulk for row in resp.json()["failed"]]
        assert [row["code"] for row in rows] == [code] * 2
        for text in [r.json()["detail"] for r in single] + [row["error"] for row in rows]:
            named = "Sites that write it: 'north'" in text
            assert named if code == "source_bound" else "site" not in text.lower(), text

    @pytest.mark.parametrize(
        ("kept_in", "commit", "write"),
        [
            (
                "gitcrud",
                "_publish",
                lambda gc, reg: gc.put("sources", "dns", gc.get("sources", "dns"), "t"),
            ),
            (
                "gitcrud",
                "_publish",
                lambda gc, reg: gc.set_key("sources", "dns", "description", "d", "t"),
            ),
            (
                "gitcrud",
                "_publish",
                lambda gc, reg: gc.put_many(
                    [("sources", "dns", gc.get("sources", "dns"))], "t", "test: same"
                ),
            ),
            ("gitcrud", "_publish", lambda gc, reg: gc.delete("sources", "proxy", "t")),
            ("directory", "_delete_raw", lambda gc, reg: reg.delete_source("proxy")),
            ("directory", "_put_raw", lambda gc, reg: reg.save_source(reg.get_source("dns"))),
        ],
        ids=["put", "set-key", "put-many", "delete", "directory-delete", "directory-save"],
        indirect=["kept_in"],
    )
    def test_no_credential_write_lands_between_the_check_and_the_commit(
        self, app, kept_in, sources, monkeypatch, commit, write
    ):
        gc, registry = app.state.gitcrud, get_source_registry()
        committer = gc if commit == "_publish" else registry
        lock = CredentialLock(app.state.org_registry.bearer_lock._path, timeout_seconds=0.05)
        real = getattr(committer, commit)
        probed: list[str] = []

        def probe(*args, **kwargs):
            with pytest.raises(CredentialLockError), lock:
                pass
            probed.append(commit)
            return real(*args, **kwargs)

        monkeypatch.setattr(committer, commit, probe)

        write(gc, registry)

        assert probed == [commit]

    def test_a_bulk_delete_answers_for_each_source(self, client, admin_headers, written):
        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "delete", "sources": ["dns", "proxy"]},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["succeeded"] == ["proxy"]
        (refused,) = resp.json()["failed"]
        assert (refused["source"], refused["code"]) == ("dns", "source_bound")
        assert "Sites that write it: 'north'" in refused["error"]

    @pytest.mark.parametrize("operator", [True, False], ids=["operator", "engineer"])
    @pytest.mark.parametrize("kept_in", ["gitcrud"], indirect=True)
    def test_an_action_lists_it_beside_every_other_violation(
        self, client, app, admin_headers, api_settings, written, operator
    ):
        define_role(app, "engineer", ["source:*", "helmvars:*", "governance:*"], scoped=False)
        caller = caller_in_group(
            app, api_settings, "engineer-without-orgs", roles=["engineer"], org_ids=[]
        )
        if operator:
            caller = client
            caller.headers.update(admin_headers)
        changes = [
            {"cls": "sources", "name": "dns", "path": "source", "value": "dns2"},
            {"cls": "no-such-class", "name": "any", "path": "a", "value": 1},
        ]

        resp = caller.post(
            "/api/v1/governance/admin/actions/validate", json={"name": "rename", "changes": changes}
        )

        assert resp.status_code == 200, resp.text
        [unknown, bound] = sorted(resp.json()["errors"])
        assert unknown.startswith("no-such-class/any:a")
        if operator:
            assert "Sites that write it: 'north'" in bound
        else:
            assert bound == "sources/dns: This change can't be made to the source here"

    @pytest.mark.parametrize(
        ("fault", "code"),
        [("held", "credentials_busy"), ("unusable", "secrets_unavailable")],
    )
    @pytest.mark.parametrize("write", ["source", "credential", "credential-sync"])
    def test_a_write_the_lock_stopped_says_to_send_it_again(
        self, client, app, admin_headers, written, tmp_path, monkeypatch, write, fault, code
    ):
        lock = app.state.org_registry.bearer_lock
        path = lock._path
        lock._timeout = 0.05
        if write == "credential-sync":
            # The record is stored by then, and the lock is lost before its token is synced.
            real = credentials_api.sync_bearer_tokens

            def then_stopped(*args):
                monkeypatch.setattr(credentials_api, "sync_bearer_tokens", real)
                stopped = CredentialLockError("not taken")
                if fault == "unusable":
                    stopped.__cause__ = OSError(errno.EIO, "no lock")
                raise stopped

            monkeypatch.setattr(credentials_api, "sync_bearer_tokens", then_stopped)
        elif fault == "unusable":
            lock._path = tmp_path

        held = fault == "held" and write != "credential-sync"
        with CredentialLock(path) if held else nullcontext():
            if write == "source":
                resp = client.delete("/api/v1/sources/proxy", headers=admin_headers)
            else:
                resp = _create(client, admin_headers)

        assert (resp.status_code, resp.json()["code"]) == (503, code), resp.text
        assert resp.headers.get("Retry-After") == ("1" if fault == "held" else None)
        assert ("is still running" in resp.json()["detail"]) is (fault == "held")

    @pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
    @pytest.mark.parametrize(
        ("version", "taken"), [("1.0.0", ["acme-okta", "dns"]), ("2.0.0", ["dns"]), (None, ["dns"])]
    )
    def test_a_bulk_deploy_answers_for_each_source(
        self, client, admin_headers, relabelled, dry_run, version, taken
    ):
        sources = [{"source": "acme-okta", "version": version}, {"source": "dns"}]

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "deploy", "dry_run": dry_run, "sources": sources},
            headers=admin_headers,
        )

        assert resp.status_code == 202, resp.text
        assert [task["source"] for task in resp.json()["deployments"]] == taken
        failed = {row["source"]: row for row in resp.json()["failed"]}
        assert failed.keys() == {"acme-okta", "dns"} - set(taken)
        for refused in failed.values():
            assert refused["code"] == "source_bound"
            assert "Sites that write it: 'north'" in refused["error"]

    def test_an_edit_that_adds_no_trouble_lands(
        self, client, admin_headers, written, okta_body, monkeypatch
    ):
        same = _edit_source(client, admin_headers, "acme-okta", okta_body, description="kept")
        off = client.patch("/api/v1/sources/dns", json={"enabled": False}, headers=admin_headers)
        assert (same.status_code, off.status_code) == (200, 200), same.text + off.text
        # A change that reached the source unchecked, as a merge by hand does.
        with monkeypatch.context() as unchecked:
            unchecked.setattr("dfe_engine.source.registry._tenancy_reader", None)
            moved = _edit_source(
                client, admin_headers, "acme-okta", okta_body, fetcher={**_OKTA, "org": "beta"}
            )
        assert moved.status_code == 200, moved.text

        again = _edit_source(
            client, admin_headers, "acme-okta", okta_body, fetcher={**_OKTA, "org": "gamma"}
        )

        assert again.status_code == 200, again.text

    def test_an_edit_is_judged_on_the_sources_it_adds(
        self, client, app, admin_headers, written, okta_body, monkeypatch
    ):
        # A change that reached the source unchecked, as a merge by hand does.
        with monkeypatch.context() as unchecked:
            unchecked.setattr("dfe_engine.source.registry._tenancy_reader", None)
            moved = _edit_source(
                client, admin_headers, "acme-okta", okta_body, fetcher={**_OKTA, "org": "beta"}
            )
        assert moved.status_code == 200, moved.text
        etag = client.get(f"{BASE}/north", headers=admin_headers).headers["ETag"]

        added = _site(
            client, admin_headers, etag=etag, writes=_writes(acme=["acme-okta", "beta-okta"])
        )
        dropped = _site(client, admin_headers, etag=etag, writes=_writes(acme=["acme-okta"]))

        assert added.status_code == 422, added.text
        assert [e["field"] for e in added.json()["errors"]] == ["relay.writes.0.sources.1"]
        assert dropped.status_code == 200, dropped.text
        assert dropped.json()["relay"]["writes"] == _writes(acme=["acme-okta"])

    def test_a_source_deleted_as_the_site_is_written_is_422(
        self, client, app, admin_headers, kept_in, sources, monkeypatch
    ):
        _lands_during_the_list_write(
            monkeypatch, app, lambda: get_source_registry().delete_source("proxy")
        )

        resp = _site(client, admin_headers, writes=_writes(acme=["proxy"]))

        assert (resp.status_code, resp.json()["code"]) == (422, "invalid_binding"), resp.text
        assert [e["field"] for e in resp.json()["errors"]] == ["relay.writes.0.sources.0"]
        assert _stored_tokens(app, "north") == []

    @pytest.mark.parametrize("query", ["", "?dry_run=true"], ids=["real", "dry-run"])
    def test_your_org_can_t_be_renamed_from_under_a_site(
        self, client, admin_headers, kept_in, sources, query
    ):
        url = "/api/v1/system/organisation"
        assert _name_your_org(client, admin_headers, "acme").status_code < 300
        assert _site(client, admin_headers, writes=_writes(acme=["home-okta"])).status_code == 201
        named = client.get(url, headers=admin_headers)

        resp = client.put(
            f"{url}{query}",
            json={"name": "beta"},
            headers={**admin_headers, "If-Match": named.headers["ETag"]},
        )

        assert (resp.status_code, resp.json()["code"]) == (409, "source_bound"), resp.text
        assert client.get(url, headers=admin_headers).json()["name"] == "acme"

    @pytest.fixture
    def relabelled(self, client, app, admin_headers, written, okta_body) -> None:
        """acme-okta deployed at 1.0.0, with a 2.0.0 that lands under another label."""
        # The app's own start-up passes ask for ClickHouse too, whenever a loaded host runs them.
        for name in ("source_view_converge", "rule_feeds_pass"):
            if (started := getattr(app.state, name, None)) is not None:
                assert started.close(30.0), name
        get_source_registry().set_deployed_version("acme-okta", "1.0.0")
        edited = _edit_source(
            client,
            admin_headers,
            "acme-okta",
            okta_body,
            fetcher={**_OKTA, "topic": "main"},
            schema_config={**okta_body["schema_config"], "ttl_days": 30},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["current"] == "2.0.0", edited.text

    @pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
    @pytest.mark.parametrize(("version", "refused"), [("1.0.0", False), ("2.0.0", True)])
    def test_a_deploy_that_moves_the_landing_label_runs_no_ddl(
        self, client, admin_headers, relabelled, monkeypatch, version, refused, dry_run
    ):
        reached: list[bool] = []

        def clickhouse(*_args, **_kwargs):
            reached.append(True)
            raise ConnectionError("no ClickHouse here")

        monkeypatch.setattr(
            "dfe_engine.clickhouse.clickhouse_manager.ClickHouseManager.get_instance",
            clickhouse,
        )

        resp = client.post(
            "/api/v1/sources/acme-okta/deploy",
            params={"version": version, "dry_run": dry_run},
            headers=admin_headers,
        )

        assert (resp.json().get("code") == "source_bound") == refused, resp.text
        assert bool(reached) == (not refused and not dry_run), resp.text

    def test_the_engine_s_own_source_is_held_to_it(
        self, client, admin_headers, api_settings, kept_in, sources
    ):
        registry = get_source_registry()
        seed_core_sources(registry=registry, settings=api_settings)
        assert _site(client, admin_headers, writes=_writes(acme=["main"])).status_code == 201

        with pytest.raises(SourceBoundError):
            registry.delete_source("main", created_by="engine", core_reconcile=True)

        assert registry.source_exists("main")


NORTH = SITES.format(org="acme", name="north")


def _keep(client, headers, query="", url=NORTH):
    """Rotate the site at *url*, leaving its old token working."""
    return client.post(f"{url}/rotate?keep_previous=true{query}", headers=headers)


def _end(client, headers, query="", url=NORTH, token=None):
    """End the old token of the site at *url*, by the name its read shows where none is given."""
    if token is None:
        token = client.get(url, headers=headers).json().get("previous_token_id") or "none"
    return client.delete(f"{url}/previous-token?previous_token_id={token}{query}", headers=headers)


@pytest.fixture
def two_tokens(client, admin_headers, sources) -> tuple[str, str]:
    """The old token and the new one of the site north, both working."""
    old = _site(client, admin_headers, writes=_writes(gamma=["dns"])).json()["token"]
    kept = _keep(client, admin_headers)
    assert kept.status_code == 200, kept.text
    return old, kept.json()["token"]


def _lines(*tokens: str) -> str:
    return "".join(f"north:{token}\n" for token in tokens)


class TestTwoTokensForASite:
    """A site changes over with its old token still working, until an operator ends it."""

    def test_both_work_until_the_old_one_is_ended(self, client, app, admin_headers, sources):
        made = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        old, etag = made.json()["token"], made.headers["ETag"]
        assert made.json()["previous_token_live_since"] is None

        dry = _keep(client, admin_headers, "&dry_run=true")
        assert (dry.status_code, dry.json()["token"]) == (200, None)
        assert dry.json()["previous_token_live_since"] == dry.json()["rotated_at"]
        assert dry.json()["previous_token_id"] is not None
        assert _bearer(app, "http") == _lines(old)

        kept = _keep(client, admin_headers)
        assert kept.status_code == 200, kept.text
        new = kept.json()["token"]
        assert _bearer(app, "http") == _lines(new, old)

        read = client.get(NORTH, headers=admin_headers)
        since = read.json()["previous_token_live_since"]
        assert since == kept.json()["rotated_at"] != made.json()["rotated_at"]
        assert read.headers["ETag"] == kept.headers["ETag"] == etag
        record = present(_record(app, "north"))
        for hidden in (old, new, record.token_id, record.previous_token_id):
            assert hidden not in read.text

        edited = _site(client, admin_headers, etag=etag, writes=_writes(beta=["dns"]))
        assert edited.json()["previous_token_live_since"] == since
        assert _bearer(app, "http") == _lines(new, old)

        assert _end(client, admin_headers, "&dry_run=true").status_code == 200
        assert _bearer(app, "http") == _lines(new, old)
        ended = _end(client, admin_headers)
        assert ended.status_code == 200, ended.text
        assert (ended.json()["token"], ended.json()["previous_token_live_since"]) == (None, None)
        assert _bearer(app, "http") == _lines(new)
        assert _stored_tokens(app, "north") == [new]

    @pytest.mark.parametrize("query", ["", "dry_run=true"], ids=["real", "dry-run"])
    def test_a_second_keep_waits_and_a_second_end_has_nothing(
        self, client, app, admin_headers, two_tokens, query
    ):
        old, new = two_tokens

        again = _keep(client, admin_headers, f"&{query}")
        assert (again.status_code, again.json()["code"]) == (409, "previous_token_live")
        assert _bearer(app, "http") == _lines(new, old)

        named = client.get(NORTH, headers=admin_headers).json()["previous_token_id"]
        [told] = re.findall(r"DELETE (\S+)", again.json()["detail"])
        ended = client.delete(told, headers=admin_headers)
        assert ended.status_code == 200, ended.text
        assert _bearer(app, "http") == _lines(new)
        none = _end(client, admin_headers, f"&{query}", token=named)
        assert (none.status_code, none.json()["code"]) == (404, "not_found")

    @pytest.mark.parametrize("keep", [True, False], ids=["keeping", "not-keeping"])
    def test_an_end_sent_again_after_a_later_rotate_ends_nothing(
        self, client, app, admin_headers, two_tokens, keep
    ):
        named = client.get(NORTH, headers=admin_headers).json()["previous_token_id"]
        assert _end(client, admin_headers).status_code == 200
        if keep:
            later = _keep(client, admin_headers)
        else:
            later = client.post(f"{NORTH}/rotate", headers=admin_headers)
        assert later.status_code == 200, later.text
        working = _bearer(app, "http")

        again = _end(client, admin_headers, token=named)

        assert (again.status_code, again.json()["code"]) == (404, "not_found")
        assert _bearer(app, "http") == working

    @pytest.mark.parametrize("how", ["rotate", "delete", "org delete"])
    def test_what_ends_both(self, client, app, admin_headers, two_tokens, how):
        left: list[str] = []
        if how == "rotate":
            resp = client.post(f"{NORTH}/rotate", headers=admin_headers)
            left = [resp.json()["token"]]
        elif how == "delete":
            resp = _delete(client, admin_headers, "north")
        else:
            for source in ("acme-okta", "acme-main"):
                gone = client.delete(f"/api/v1/sources/{source}", headers=admin_headers)
                assert gone.is_success, gone.text
            resp = client.delete("/api/v1/orgs/acme", headers=admin_headers)

        assert resp.status_code < 300, resp.text
        assert _stored_tokens(app, "north") == left
        assert _bearer(app, "http") == (_lines(*left) or "\n")

    def test_no_other_kind_keeps_one(self, client, app, admin_headers, acme_admin, named):
        token = _create(client, admin_headers).json()["token"]
        assert _windows(client, admin_headers, _kerberos()).status_code == 201

        for name in ("agents", "hosts"):
            resp = _keep(client, admin_headers, url=f"{BASE}/{name}")
            assert resp.status_code == 422, resp.text
            assert [e["field"] for e in resp.json()["errors"]] == ["keep_previous"]
        assert _stored_tokens(app, "agents") == [token]
        assert _end(client, admin_headers, url=f"{BASE}/agents").status_code == 404
        assert _end(client, acme_admin, url=f"{BASE}/agents").status_code == 404

    @pytest.mark.parametrize("stops", ["the token", "the record", "another write"])
    def test_a_keep_that_fails_leaves_the_old_token_working(
        self, client, app, admin_headers, sources, replica_b, monkeypatch, stops
    ):
        made = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        working = [made.json()["token"]]

        def peer_rotates() -> None:
            working[:] = [_keep(replica_b, admin_headers).json()["token"], *working]

        with monkeypatch.context() as patched:
            if stops == "the token":
                _secrets_fail(patched, app, first=1, calls=1, error=SecretsError)
            elif stops == "the record":
                _second_write_dies(patched, app)
            else:
                _first_write_lands_before(patched, app, "put", peer_rotates)
            resp = _keep(client, admin_headers)

        expected = {"the token": 503, "the record": 500, "another write": 409}
        assert resp.status_code == expected[stops], resp.text
        assert _bearer(app, "http") == _lines(*working)
        assert _stored_tokens(app, "north") == sorted(working)

    @pytest.mark.parametrize(
        ("stops", "said"),
        [
            ("the secrets", "refused an ingest credential token"),
            ("the disk", "Nothing changed and the old token still works"),
            ("the sync", "The old token may still work"),
            ("the record", "The old token is off the receiver"),
            ("another write", "changed while this request was writing it"),
        ],
    )
    def test_an_end_that_fails_can_be_sent_again(
        self, client, app, admin_headers, two_tokens, replica_b, monkeypatch, stops, said
    ):
        old, new = two_tokens
        after = [new]

        def peer_rotates() -> None:
            resp = replica_b.post(f"{NORTH}/rotate", headers=admin_headers)
            after[:] = [resp.json()["token"]]

        with monkeypatch.context() as patched:
            if stops == "the secrets":
                _bearer_secrets_refuse(patched, app)
            elif stops == "the disk":
                _disk_is_full(patched)
            elif stops == "the sync":
                _bearer_secrets_refuse(patched, app, OSError)
            elif stops == "the record":
                _records_will_not_change(patched)
            else:
                _first_write_lands_before(patched, app, "put", peer_rotates)
            resp = _end(client, admin_headers)

        assert resp.status_code == (409 if stops == "another write" else 503), resp.text
        assert said in resp.json()["detail"]
        if stops == "the disk":
            assert _bearer(app, "http") == _lines(new, old)
            assert _stored_tokens(app, "north") == sorted([new, old])
        if stops == "the record":
            assert _bearer(app, "http") == _lines(new)
        if stops != "another write":
            assert _end(client, admin_headers).status_code == 200
        assert _bearer(app, "http") == _lines(*after)
        assert _stored_tokens(app, "north") == after

    def test_an_end_keeps_a_record_edited_while_its_token_went(
        self, client, app, admin_headers, two_tokens, monkeypatch, audit_events
    ):
        _, new = two_tokens
        path = app.state.org_registry._dir / "ingest-credentials" / "north.yaml"

        def edited_by_hand() -> None:
            listed = re.sub(r"(?m)^( *)- dns$", r"\1- dns\n\1- proxy", path.read_text())
            path.write_text(listed)

        _lands_during_the_revoke(monkeypatch, edited_by_hand)
        resp = _end(client, admin_headers)

        assert (resp.status_code, resp.json()["code"]) == (409, "conflict"), resp.text
        assert "old token is off the receiver" in resp.json()["detail"]
        relay = present(present(_record(app, "north")).relay)
        assert relay.writes[0].sources == ["dns", "proxy"]
        assert _stored_tokens(app, "north") == [new]
        logged = [e["event"] for e in audit_events]
        assert logged.count("resource.ingest_credential.previous_token_ended") == 1

    def test_an_org_that_has_gone_stops_only_a_write_that_adds_to_it(
        self, client, app, admin_headers, two_tokens
    ):
        (app.state.org_registry._dir / "gamma.yaml").unlink()

        assert _end(client, admin_headers).status_code == 200
        kept = _keep(client, admin_headers)
        assert kept.status_code == 200, kept.text
        assert _stored_tokens(app, "north") == sorted([two_tokens[1], kept.json()["token"]])

        etag = kept.headers["ETag"]
        more = _site(client, admin_headers, etag=etag, writes=_writes(gamma=["dns", "proxy"]))
        assert (more.status_code, more.json()["code"]) == (422, "invalid_binding"), more.text
        beside = _writes(gamma=["dns"], acme=["dns"])
        edited = _site(client, admin_headers, etag=etag, writes=beside)
        assert edited.status_code == 200, edited.text


class TestAReceiverWithNoRelay:
    """A site's credential is written only where the deployed dfe-receiver reads one."""

    @pytest.mark.parametrize("query", ["", "?dry_run=true"], ids=["real", "dry-run"])
    @pytest.mark.parametrize(
        ("relay", "status", "code"),
        [
            ("missing", 409, "relay_unsupported"),
            ("open", 409, "relay_unsupported"),
            ("broken", 500, "contract_unreadable"),
        ],
    )
    def test_none_is_created_or_changed_and_one_is_deleted(
        self, client, app, admin_headers, sources, receiver, query, relay, status, code
    ):
        receiver("read")
        made = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        assert made.status_code == 201, made.text
        etag = made.headers["ETag"]
        receiver(relay)

        created = _site(client, admin_headers, "south", query=query, writes=_writes(acme=["dns"]))
        changed = _site(client, admin_headers, etag=etag, query=query, writes=_writes(beta=["dns"]))

        for resp in (created, changed):
            assert (resp.status_code, resp.json()["code"]) == (status, code), resp.text
        assert _stored_tokens(app, "south") == []
        assert client.get(NORTH, headers=admin_headers).headers["ETag"] == etag
        assert _create(client, admin_headers).status_code == 201
        assert _delete(client, admin_headers, "north", etag, query).status_code == 200

    @pytest.mark.parametrize(("relay", "held"), [("read", True), ("missing", None)])
    def test_the_overlay_sets_what_a_site_needs_and_the_next_sync_commits_nothing(
        self, client, app, admin_headers, sources, tmp_path, receiver, relay, held
    ):
        receiver("read")
        made = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        assert made.status_code == 201, made.text
        receiver(relay)
        gc = _wire(app, tmp_path)
        doc = gc.get("helmvars", RECEIVER_OVERLAY)
        set_path(doc, "config.routing.dlq.file_max_bytes", 2 << 20)
        gc.put("helmvars", RECEIVER_OVERLAY, doc, "test", message="test: bound the dead letters")
        sync = "/api/v1/apps/dfe-receiver/main/routing/sync"

        first = client.post(sync, headers=admin_headers)
        assert (first.status_code, first.json()["changed"]) == (200, True), first.text
        config = gc.get("helmvars", RECEIVER_OVERLAY)["config"]
        head = gc.head_revision()

        assert get_path(config, "routing.dlq.file_durable") is held
        assert get_path(config, "routing.dlq.file_max_bytes") == 2 << 20
        assert get_path(config, "server.acknowledgements.enabled") is held
        again = client.post(sync, headers=admin_headers)
        assert (again.status_code, again.json()["changed"]) == (200, False), again.text
        assert gc.head_revision() == head

    def test_a_site_it_can_t_read_leaves_the_overlay_until_it_can(
        self, client, app, admin_headers, sources, tmp_path, receiver
    ):
        gc = _wire(app, tmp_path)
        receiver("read")
        token = _site(client, admin_headers, writes=_writes(beta=["dns"])).json()["token"]

        def bound() -> list[str]:
            config = gc.get("helmvars", RECEIVER_OVERLAY)["config"]
            return sorted(config["ingest_bindings"]["credentials"])

        assert bound() == ["north"]
        receiver("missing")
        assert _create(client, admin_headers, listeners=["http"]).json()["apps_sync_error"] is None
        assert bound() == ["agents"]
        assert token not in _bearer(app, "http")

        receiver("read")
        assert _delete(client, admin_headers).status_code == 200
        assert bound() == ["north"]
        assert _bearer(app, "http") == _lines(token)


class TestAChartDeployedWithoutSites:
    """On Kubernetes a site waits for the charts to say the apps are deployed for one."""

    @pytest.mark.parametrize("query", ["", "?dry_run=true"], ids=["real", "dry-run"])
    @pytest.mark.parametrize(
        ("target", "ready", "status"),
        [
            ("kubernetes", False, 409),
            ("kubernetes", True, 201),
            ("docker", False, 201),
        ],
    )
    def test_a_site_is_created_only_where_the_apps_are_deployed_for_one(
        self, client, app, admin_headers, sources, receiver, query, target, ready, status
    ):
        receiver("read")
        app.state.settings.deployment.target = target
        app.state.settings.ingest.relay_ready = ready

        resp = _site(client, admin_headers, query=query, writes=_writes(acme=["dns"]))

        if status == 409:
            assert (resp.status_code, resp.json()["code"]) == (409, "relay_delivery_unsafe")
            assert 'dfe.hyperi.io/relay: "true"' in resp.json()["detail"]
        else:
            assert resp.status_code == (200 if query else status), resp.text
        assert bool(_stored_tokens(app, "north")) is (status == 201 and not query)
        assert _create(client, admin_headers).status_code == 201

    @pytest.mark.parametrize(("text", "ready"), [("true", True), ("false", False)])
    def test_the_environment_sets_it(self, monkeypatch, text, ready):
        monkeypatch.setenv("DFE_ENGINE_INGEST_RELAY_READY", text)

        assert _get_env_overrides()["ingest"]["relay_ready"] is ready


class TestASettingThatCouldLoseASitesRecords:
    """Refused by name on every route that could deliver it, and mended through the same ones."""

    ON = "routing.dlq.file_enabled"

    @pytest.fixture
    def base(self, app, tmp_path) -> Callable[[bool], None]:
        """Write the receiver's base config on a Compose stack, its dead letter file on or off."""
        directory = tmp_path / "base"
        directory.mkdir()
        app.state.settings.deployment.app_config_base_dir = str(directory)

        def write(on: bool) -> None:
            text = json.dumps({"routing": {"dlq": {"file_enabled": on}}})
            (directory / "dfe-receiver.yaml").write_text(text, encoding="utf-8")

        write(True)
        return write

    def _held(self, resp) -> None:
        assert (resp.status_code, resp.json()["code"]) == (409, "relay_delivery_unsafe"), resp.text
        assert self.ON in resp.json()["detail"]

    @pytest.mark.parametrize("query", ["", "?dry_run=true"], ids=["real", "dry-run"])
    def test_no_site_is_created_and_one_there_still_changes(
        self, client, app, admin_headers, sources, tmp_path, receiver, base, query
    ):
        receiver("read")
        _compose(app, tmp_path)
        made = _site(client, admin_headers, writes=_writes(acme=["dns"]))
        assert made.status_code == 201, made.text
        base(False)

        self._held(_site(client, admin_headers, "south", query=query, writes=_writes(acme=["dns"])))
        assert _stored_tokens(app, "south") == []
        south = SITES.format(org="acme", name="south")
        assert client.get(south, headers=admin_headers).status_code == 404

        etag = made.headers["ETag"]
        both = {"writes": _writes(acme=["dns"]), "listeners": ["http", "otlp"]}
        self._held(_site(client, admin_headers, etag=etag, query=query, **both))
        assert present(_record(app, "north")).listeners == ["http"]
        changed = _site(client, admin_headers, etag=etag, query=query, writes=_writes(beta=["dns"]))
        assert changed.status_code == 200, changed.text
        assert changed.json()["apps_sync_error"] is None
        assert _create(client, admin_headers).status_code == 201

    @pytest.mark.parametrize("closes", [True, False], ids=["closing", "already-closed"])
    def test_a_fault_landing_before_the_site_is_stored_refuses_it(
        self, client, app, admin_headers, sources, tmp_path, receiver, base, monkeypatch, closes
    ):
        receiver("read")
        _compose(app, tmp_path)
        if not closes:
            assert _create(client, admin_headers, listeners=["http"]).status_code == 201
        _first_write_lands_before(monkeypatch, app, "put", lambda: base(False))

        resp = _site(client, admin_headers, writes=_writes(acme=["dns"]))

        self._held(resp)
        assert _record(app, "north") is None
        assert _stored_tokens(app, "north") == []
        detail = resp.json()["detail"]
        opening = "POST /api/v1/ingest/listeners/http/open"
        assert ("No credential was created" in detail and opening in detail) is closes

    def test_the_first_binding_waits_until_the_overlay_is_mended(
        self, client, app, admin_headers, acme_admin, sources, tmp_path, receiver
    ):
        receiver("read")
        assert _site(client, admin_headers, writes=_writes(acme=["dns"])).status_code == 201
        receiver("missing")
        gc = _wire(app, tmp_path)
        doc = gc.get("helmvars", RECEIVER_OVERLAY)
        set_path(doc, f"config.{self.ON}", False)
        gc.put("helmvars", RECEIVER_OVERLAY, doc, "test", message="test: no dead letter file")
        receiver("read")
        head = gc.head_revision()

        self._held(client.post(f"{RECEIVER_APP}/routing/sync", headers=admin_headers))
        assert gc.head_revision() == head
        # An instance whose source is gone, which the same pass removes after the receiver.
        ghost = "dfe-fetcher-ghost-values"
        deploy = {"service": "dfe-fetcher", "instance": "ghost"}
        gc.put("helmvars", ghost, {"deploy": deploy}, "test", message="test: deploy ghost")
        # Any other write that syncs the apps lands, and says why the overlay did not.
        assert self.ON in _create(client, admin_headers).json()["apps_sync_error"]
        assert ghost not in gc.list("helmvars")
        scoped = _create(client, acme_admin, name="scoped").json()["apps_sync_error"]
        assert scoped == "an app overlay was not written; the engine log has the reason"
        head = gc.head_revision()
        assert get_path(gc.get("helmvars", RECEIVER_OVERLAY), "config.ingest_bindings") is None
        tenancy = Tenancy.read(app.state.org_registry)
        registry = SourceRegistry(crud=gc)
        done = derived.reconcile(gc, registry, app.state.settings, tenancy=tenancy)
        assert not [change for change in done if "dfe-receiver" in change]

        mended = client.put(
            f"{RECEIVER_APP}/config",
            json={"changes": {f"config.{self.ON}": True}},
            headers=admin_headers,
        )
        assert mended.status_code == 200, mended.text
        synced = client.post(f"{RECEIVER_APP}/routing/sync", headers=admin_headers)
        assert (synced.status_code, synced.json()["changed"]) == (200, True), synced.text

    def test_an_operator_s_config_write_is_judged(
        self, client, app, admin_headers, sources, tmp_path, receiver
    ):
        receiver("read")
        gc = _wire(app, tmp_path)
        assert _site(client, admin_headers, writes=_writes(acme=["dns"])).status_code == 201

        def put(on: bool):
            return client.put(
                f"{RECEIVER_APP}/config",
                json={"changes": {f"config.{self.ON}": on}},
                headers=admin_headers,
            )

        head = gc.head_revision()
        self._held(put(False))
        assert gc.head_revision() == head
        change = {"cls": "helmvars", "name": RECEIVER_OVERLAY, "path": f"config.{self.ON}"}
        action = {
            "name": "drop-dead-letter-file",
            "description": "drop the dead letter file",
            "required_action": "action:invoke:drop-dead-letter-file",
            "changes": [{**change, "value": False}],
        }
        actions = "/api/v1/governance"
        made = client.post(f"{actions}/admin/actions", json=action, headers=admin_headers)
        assert made.status_code == 201, made.text
        head = gc.head_revision()
        invoked = client.post(
            f"{actions}/actions/drop-dead-letter-file/invoke", headers=admin_headers
        )
        assert (invoked.status_code, invoked.json()["code"]) == (422, "invalid_document")
        assert self.ON in invoked.json()["detail"]
        assert gc.head_revision() == head
        assert put(True).status_code == 200

    @pytest.mark.parametrize("operator", [True, False], ids=["operator", "engineer"])
    @pytest.mark.parametrize("way", ["overlay-write", "action-validated", "action-invoked"])
    def test_the_reason_goes_only_to_a_caller_who_may_list_a_site(
        self,
        client,
        app,
        admin_headers,
        api_settings,
        sources,
        tmp_path,
        receiver,
        way,
        operator,
    ):
        receiver("read")
        gc = _wire(app, tmp_path)
        assert _site(client, admin_headers, writes=_writes(acme=["dns"])).status_code == 201
        head = gc.head_revision()
        define_role(app, "engineer", ["helmvars:*", "governance:*", "action:*"], scoped=False)
        caller = caller_in_group(
            app, api_settings, "engineer-without-orgs", roles=["engineer"], org_ids=[]
        )
        if operator:
            caller = client
            caller.headers.update(admin_headers)
        path = f"config.{self.ON}"
        action = {
            "name": "tune-receiver",
            "description": "change one receiver setting",
            "required_action": "action:invoke:tune-receiver",
            "changes": [
                {"cls": "helmvars", "name": RECEIVER_OVERLAY, "path": path, "value": False}
            ],
        }
        actions = "/api/v1/governance"
        if way == "action-invoked":
            assert caller.post(f"{actions}/admin/actions", json=action).status_code == 201
            head = gc.head_revision()

        with _logged() as lines:
            if way == "overlay-write":
                url = f"/api/v1/helm/files/{RECEIVER_OVERLAY}/vars/{path}"
                resp = caller.put(url, json={"value": False})
            elif way == "action-validated":
                resp = caller.post(f"{actions}/admin/actions/validate", json=action)
            else:
                resp = caller.post(f"{actions}/actions/tune-receiver/invoke")

        answers = {
            "overlay-write": (409, "relay_delivery_unsafe" if operator else "setting_refused"),
            "action-validated": (200, None),
            "action-invoked": (422, "invalid_document"),
        }
        assert (resp.status_code, resp.json().get("code")) == answers[way], resp.text
        assert self.ON in resp.text
        for word in ("relay", "remote site", "credential"):
            assert (word in resp.text) is operator, resp.text
        reason = "With a relay credential, dfe-receiver could lose"
        assert (reason in resp.text) is operator
        assert operator or [line for line in lines if reason in line]
        assert gc.head_revision() == head

    @pytest.mark.parametrize(
        ("setting", "value", "when", "status", "code"),
        [
            (ON, False, "a-site-is-read-only-after-the-dry-run", 422, "invalid_document"),
            (ON, False, "a-credential-does-not-load", 422, "invalid_document"),
            ("extraEnv", "9" * 5000, "a-site-is-held", 422, "invalid_document"),
            (ON, {"$unset": True}, "no-overlay-is-there", 200, None),
        ],
    )
    def test_an_action_answers_each_refusal_by_its_code(
        self,
        client,
        app,
        admin_headers,
        sources,
        tmp_path,
        receiver,
        monkeypatch,
        setting,
        value,
        when,
        status,
        code,
    ):
        receiver("read")
        gc = _wire(app, tmp_path)
        path = f"config.{setting}"
        if setting == "extraEnv":
            path = "extraEnv.DFE_RECEIVER_ROUTING__DLQ__FILE_MAX_BYTES"
        name = RECEIVER_OVERLAY
        if when == "no-overlay-is-there":
            name = "dfe-receiver-spare-values"
        action = {
            "name": "tune-receiver",
            "description": "change one receiver setting",
            "required_action": "action:invoke:tune-receiver",
            "changes": [{"cls": "helmvars", "name": name, "path": path, "value": value}],
        }
        actions = "/api/v1/governance"
        made = client.post(f"{actions}/admin/actions", json=action, headers=admin_headers)
        assert made.status_code == 201, made.text

        if when != "no-overlay-is-there":
            assert _site(client, admin_headers, writes=_writes(acme=["dns"])).status_code == 201
        raced: list[bool] = []
        if when == "a-site-is-read-only-after-the-dry-run":
            # The dry run judges no site, and the write does.
            held = source_registry.current_tenancy()
            monkeypatch.setattr(source_registry, "_tenancy_reader", Tenancy)
            real = governance_api.route_write

            def racing(**kwargs):
                raced.append(True)
                monkeypatch.setattr(source_registry, "_tenancy_reader", lambda: held)
                return real(**kwargs)

            monkeypatch.setattr(governance_api, "route_write", racing)
        if when == "a-credential-does-not-load":
            credentials = app.state.org_registry.ingest_credentials
            monkeypatch.setattr(credentials, "list", _raising(ValueError("north.yaml")))

        head = gc.head_revision()

        resp = client.post(f"{actions}/actions/tune-receiver/invoke", headers=admin_headers)

        assert (resp.status_code, resp.json().get("code")) == (status, code), resp.text
        assert bool(raced) is (when == "a-site-is-read-only-after-the-dry-run"), resp.text
        assert status == 422 or resp.json()["changed"] is False
        assert gc.head_revision() == head

    def test_an_undeploy_is_judged_by_the_base_config_it_leaves(
        self, client, app, admin_headers, sources, tmp_path, receiver, base
    ):
        receiver("read")
        gc = _compose(app, tmp_path)
        doc = gc.get("helmvars", RECEIVER_OVERLAY)
        set_path(doc, f"config.{self.ON}", True)
        gc.put("helmvars", RECEIVER_OVERLAY, doc, "test", message="test: keep a dead letter file")
        assert _site(client, admin_headers, writes=_writes(acme=["dns"])).status_code == 201
        base(False)

        self._held(client.delete(RECEIVER_APP, headers=admin_headers))
        assert RECEIVER_OVERLAY in gc.list("helmvars")

        base(True)
        gone = client.delete(RECEIVER_APP, headers=admin_headers)
        assert gone.status_code == 200, gone.text
        assert RECEIVER_OVERLAY not in gc.list("helmvars")

    def test_a_source_whose_app_must_stay_parks_no_copy_of_it(
        self, client, app, admin_headers, sources, tmp_path, receiver, base
    ):
        receiver("read")
        app.state.settings.deployment.hosted_instances = "dfe-transform-vrl=edge"
        gc = _compose(app, tmp_path)
        assert _deploy_vrl(client, admin_headers, "edge").status_code == 200
        program = "/api/v1/apps/dfe-transform-vrl/edge/files/transforms/010_a.vrl"
        wrote = client.put(program, json={"content": ".a = 1\n"}, headers=admin_headers)
        assert wrote.status_code == 200, wrote.text
        assert _site(client, admin_headers, writes=_writes(acme=["dns"])).status_code == 201
        # After the site, because its sync compiles this block again.
        vrl = instances.instance_of("dfe-transform-vrl", "edge")
        doc = gc.get("helmvars", vrl.overlay_name)
        set_path(doc, "config.source.acknowledgements.enabled", True)
        gc.put("helmvars", vrl.overlay_name, doc, "test", message="test: hold the input")
        (tmp_path / "base" / "dfe-transform-vrl.yaml").write_text(
            json.dumps({"source": {"acknowledgements": {"enabled": False}}}), encoding="utf-8"
        )

        slept = client.patch(
            "/api/v1/sources/edge", json={"state": "dormant"}, headers=admin_headers
        )

        assert slept.status_code == 200, slept.text
        assert "source.acknowledgements" in slept.json()["apps_sync_error"]
        assert gc.get("helmvars", vrl.overlay_name) == doc
        assert vrl.parked_name not in gc.list("helmvars")
