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

import errno
import functools
import json
import math
import os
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

from dfe_engine.api.deps import _registries
from dfe_engine.api.v1 import ingest as ingest_api
from dfe_engine.api.v1 import ingest_credentials as credentials_api
from dfe_engine.api.v1 import orgs as orgs_api
from dfe_engine.api.v1 import sources as sources_api
from dfe_engine.appmgmt import appconfig, catalogue
from dfe_engine.gitcrud import ConcurrencyConflictError, GitCrud, default_registry
from dfe_engine.gitcrud.engine import get_path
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
from dfe_engine.orgs.home import PLAIN_FILE
from dfe_engine.orgs.ingest_credentials import (
    BEARER_LISTENERS,
    LISTENER_SECTIONS,
    SYNTHETIC_DATA_CREDENTIAL,
    IngestCredential,
    IngestListener,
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
from dfe_engine.orgs.token_listeners import PLAIN_FILE as LISTENERS_FILE
from dfe_engine.orgs.token_listeners import TokenListenerStore, UnreadableListenersError
from dfe_engine.secrets import SecretNameHeldError
from dfe_engine.settings import IngestSettings, WecSettings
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

BASE = "/api/v1/orgs/acme/ingest-credentials"
CREATE = {"If-None-Match": "*"}
RECEIVER_OVERLAY = "dfe-receiver-main-values"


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


REFUSALS = pytest.mark.parametrize(
    ("failure", "said", "retry_after"),
    [
        (GitopsUnavailableError("forge down"), "unreachable", "1"),
        (GitopsRefusedError("the remote refused the push"), "refused the write", None),
        (GitopsRemoteError("unexpected http resp 401"), "a retry will not fix it", None),
    ],
    ids=["forge-down", "push-refused", "credential-rejected"],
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


def _hunt(client, headers) -> None:
    body = {
        "name": "h1",
        "cron": "*/5 * * * *",
        "rules": ["certutil"],
        "global_source_table_name": "dfe.main",
        "global_target_table_name": "dfe.detection",
        "customers": ["acme"],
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
        real = tempfile.mkstemp

        def full(*args, **kwargs):
            if Path(kwargs.get("dir", "")).name == "ingest-credentials":
                raise OSError(28, "No space left on device")
            return real(*args, **kwargs)

        monkeypatch.setattr(tempfile, "mkstemp", full)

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
        ids=["forge-down", "push-refused", "credential-rejected", "disk", "conflict"],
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
        define_role(app, "acme_ingest", ["org:read", "org:ingest_credentials:write"], scoped=True)
        tenant = caller_in_group(
            app, api_settings, "tenant", roles=["acme_ingest"], org_ids=["acme"]
        )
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
        assert "'agents' of org 'acme', 1 of orgs you can't read" in refused.text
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
    def test_an_org_another_org_s_credential_binds_is_kept(self, client, admin_headers, orgs):
        _create(client, admin_headers, orgs=["acme", "beta"])

        resp = client.delete("/api/v1/orgs/beta", headers=admin_headers)

        assert resp.status_code == 409
        assert resp.json()["code"] == "org_bound"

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


class TestAPutBackThatFails:
    """A create the bearer secrets refuse, whose record cannot be put back, keeps its token."""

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
