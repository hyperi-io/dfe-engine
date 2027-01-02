#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_unreadable_org.py
#  Purpose:      One org file that does not load skips that org, and opens nothing of it to another
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dfe_engine.api.deps import _registries
from dfe_engine.governance.ch.bindings import derive_group_bindings
from dfe_engine.governance.ch.render import render_materialise
from dfe_engine.orgs.ingest_tokens import (
    bearer_secret_path,
    compile_listener_auth,
    resync_bearer_tokens,
)
from dfe_engine.orgs.tenancy import Tenancy, compile_ingest_bindings
from dfe_engine.settings import DFESettings, SeedOrg
from dfe_engine.synthetic_data.credential import stream_credential
from tests.support.reauth import create_app_without_reauth

from .test_ingest_credentials import _name_your_org, orgs  # noqa: F401

LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"
ORGS = "/api/v1/orgs"
PASSWORD = "Correct-Horse-Battery-9"
UNASSIGNED = {"default_org": "unassigned", "orgs": ["unassigned"]}

BROKEN = ["damaged", "empty", "mode 0"]


def _break(app: FastAPI, how: str, org: str = "acme") -> Path:
    """Leave *org*'s file as one that does not load."""
    path = app.state.org_registry._dir / f"{org}.yaml"
    if how == "mode 0":
        if os.geteuid() == 0:
            pytest.skip("root reads a mode 0 file")
        path.chmod(0)
    else:
        path.write_text("a: [" if how == "damaged" else "", encoding="utf-8")
    return path


@contextmanager
def _restarted(settings: DFESettings) -> Generator[TestClient]:
    """The engine started again over the same files."""
    _registries.clear()
    app = create_app_without_reauth(settings=settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    _registries.clear()


def _files(*roots: Path) -> dict[str, bytes]:
    """Every readable file under *roots*, by path."""
    found = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_file() and os.access(path, os.R_OK) and path.suffix != ".lock":
                found[str(path)] = path.read_bytes()
    return found


def _credential(
    client: TestClient, headers: dict[str, str], org: str, name: str, **body: object
) -> None:
    resp = client.put(
        f"{ORGS}/{org}/ingest-credentials/{name}",
        json=body,
        headers={**headers, "If-None-Match": "*"},
    )
    assert resp.status_code == 201, resp.text


@pytest.fixture
def people(app: FastAPI, request: pytest.FixtureRequest) -> str:
    """ann and an API key of acme, bob of beta. Returns the acme key's token."""
    request.getfixturevalue("orgs")
    app.state.account_store.create("ann", PASSWORD, groups=["acme-viewers"], org="acme")
    app.state.account_store.create("bob", PASSWORD, groups=["beta-viewers"], org="beta")
    _, token = app.state.api_key_store.create("acme-key", groups=["acme-viewers"], org="acme")
    return token


@pytest.mark.parametrize("how", BROKEN)
def test_the_engine_starts_without_the_org_and_serves_the_others(
    how: str,
    app: FastAPI,
    client: TestClient,
    api_settings: DFESettings,
    admin_headers: dict[str, str],
    people: str,
    audit_events: list[dict],
):
    healthy = client.get("/readyz").status_code
    path = _break(app, how)
    before = _files(path.parent) if how != "mode 0" else {}
    api_settings.orgs.seed_orgs = [SeedOrg(name="acme"), SeedOrg(name="gamma")]

    with _restarted(api_settings) as after:
        # As ready as with every file loading: no ClickHouse answers here either way.
        assert after.get("/readyz").status_code == healthy
        for _ in range(2):
            listed = after.get(ORGS, headers=admin_headers)
            assert [org["name"] for org in listed.json()["items"]] == ["beta"]
        assert after.post(LOGIN, json={"username": "bob", "password": PASSWORD}).status_code == 200
        for refused in (
            after.post(LOGIN, json={"username": "ann", "password": PASSWORD}),
            after.get(ME, headers={"X-API-Key": people}),
        ):
            assert (refused.status_code, refused.json()["code"]) == (401, "org_unreadable")

    reported = [e for e in audit_events if e.get("file", "").endswith("acme.yaml")]
    assert [e["event"] for e in reported] == [
        "org file does not load, so its org is skipped until it is fixed"
    ]
    # No seed writes over the file, and none is created while its tenant ids can't be checked.
    assert path.exists()
    assert not (path.parent / "gamma.yaml").exists()
    if before:
        assert _files(path.parent) == before


@pytest.mark.parametrize("how", BROKEN)
def test_a_write_that_needs_the_file_is_503_and_changes_nothing(
    how: str,
    app: FastAPI,
    client: TestClient,
    api_settings: DFESettings,
    admin_headers: dict[str, str],
    people: str,
):
    _credential(client, admin_headers, "acme", "agents", listeners=["http"])
    path = _break(app, how)
    roots = (path.parent, Path(api_settings.secrets.path), app.state.account_store._dir.parent)
    before = _files(*roots)
    new = {**admin_headers, "If-None-Match": "*"}

    refused = [
        client.post(ORGS, headers=admin_headers, json={"name": "acme"}),
        client.post(ORGS, headers=admin_headers, json={"name": "gamma"}),
        client.put(f"{ORGS}/beta", headers=admin_headers, json={"org_ids": ["beta", "b2"]}),
        client.put(f"{ORGS}/acme", headers=admin_headers, json={"display_name": "x"}),
        client.delete(f"{ORGS}/acme", headers=admin_headers),
        client.put(f"{ORGS}/acme/ingest-credentials/more", headers=new, json={}),
        client.delete(
            f"{ORGS}/acme/ingest-credentials/agents",
            headers={**admin_headers, "If-Match": "*"},
        ),
        client.put(
            f"{ORGS}/beta/ingest-credentials/more", headers=new, json={"orgs": ["beta", "acme"]}
        ),
        client.post(
            "/api/v1/auth/accounts",
            headers=admin_headers,
            json={
                "username": "cat",
                "password": PASSWORD,
                "org": "acme",
                "name": "Cat",
                "groups": ["acme-viewers"],
            },
        ),
        client.post(
            "/api/v1/auth/api-keys",
            headers=admin_headers,
            json={"name": "more", "org": "acme", "groups": ["acme-viewers"]},
        ),
        client.put("/api/v1/system/organisation", headers=new, json={"name": "acme"}),
        client.post(
            "/api/v1/auth/groups",
            headers=admin_headers,
            json={"name": "readers", "org_ids": ["acme"], "roles": ["org_viewer"]},
        ),
        # A tenant id held in the unread file could be any org's.
        client.post(
            "/api/v1/auth/groups",
            headers=admin_headers,
            json={"name": "readers", "org_ids": ["acme-prod"], "roles": ["org_viewer"]},
        ),
    ]

    assert [(r.status_code, "acme.yaml" in r.text) for r in refused] == [(503, True)] * len(refused)
    assert _files(*roots) == before

    kept = client.put(f"{ORGS}/beta", headers=admin_headers, json={"display_name": "Beta"})
    assert kept.status_code == 200, kept.text


@pytest.mark.usefixtures("orgs")
def test_tokens_bindings_and_listeners_stay_closed(
    app: FastAPI,
    client: TestClient,
    admin_headers: dict[str, str],
):
    _credential(client, admin_headers, "acme", "agents", listeners=["http"])
    _credential(client, admin_headers, "beta", "shared", listeners=["otlp"], orgs=["beta", "acme"])
    _credential(client, admin_headers, "beta", "own", listeners=["grpc"])
    assert _name_your_org(client, admin_headers, "acme").status_code == 200
    registry, secrets = app.state.org_registry, app.state.dfe_secrets
    _break(app, "damaged")

    assert resync_bearer_tokens(registry, secrets, None)
    assert secrets.get_or_none(bearer_secret_path("http")) == "\n"
    assert secrets.get_or_none(bearer_secret_path("otlp")) == "\n"
    assert secrets.get_or_none(bearer_secret_path("grpc")).startswith("own:")

    tenancy = Tenancy.read(registry)
    assert tenancy.default_tenant_id() == "unassigned"
    assert compile_ingest_bindings(tenancy)["credentials"] == {
        "agents": UNASSIGNED,
        "own": {"default_org": "beta", "orgs": ["beta"]},
        "shared": UNASSIGNED,
    }

    stored = registry.token_listeners.get()
    opened = client.post("/api/v1/ingest/listeners/http/open", headers=admin_headers)
    assert (opened.status_code, registry.token_listeners.get()) == (503, stored)
    # A stored list without the listener still leaves it needing a token.
    registry.token_listeners.release(["http"], actor="test")
    auth = compile_listener_auth(Tenancy.read(registry), app.state.settings.secrets)
    assert auth["http"]["mode"] == "bearer"


def test_a_group_reaching_the_org_and_another_gets_no_clickhouse_user():
    groups = [
        SimpleNamespace(name=name, scope_org="", org_ids=ids, roles=["org_viewer"])
        for name, ids in (("both", ["acme", "beta"]), ("betas", ["beta"]))
    ]
    beta = SimpleNamespace(name="beta", org_ids=["beta"])

    bindings = derive_group_bindings(groups, [beta], unreadable=frozenset({"acme"}))

    assert [b.group for b in bindings] == ["betas"]


def test_the_projection_keeps_the_row_of_an_org_it_could_not_read():
    beta = SimpleNamespace(name="beta", org_ids=["beta"], display_name="", enabled=True)

    deleted = render_materialise([beta], [], keep_orgs=["acme"])[-2]

    assert "name NOT IN ('beta', 'acme')" in deleted


@pytest.mark.usefixtures("orgs")
def test_hyperdx_gives_no_connection_to_a_caller_reaching_the_org_and_another(
    app: FastAPI,
    client: TestClient,
    admin_headers: dict[str, str],
):
    # dee's account names no org, so it is bound to yours.
    assert _name_your_org(client, admin_headers, "beta").status_code == 200
    app.state.group_store.create("both", ["org_viewer"])
    app.state.group_store.update("both", org_ids=["acme", "beta"])
    app.state.account_store.create("dee", PASSWORD, groups=["both"])
    app.state.group_store.add_member("both", "dee")
    token = client.post(LOGIN, json={"username": "dee", "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {token['access_token']}"}
    healthy = client.get("/api/v1/hyperdx/connection", headers=headers)
    assert healthy.json()["code"] == "no_single_org", healthy.text
    _break(app, "damaged")

    resp = client.get("/api/v1/hyperdx/connection", headers=headers)

    assert (resp.status_code, resp.json()["code"]) == (403, "no_single_org")


@pytest.mark.usefixtures("orgs")
def test_your_org_unreadable_keeps_setup_finished_and_lets_you_name_another(
    app: FastAPI,
    client: TestClient,
    admin_headers: dict[str, str],
):
    assert _name_your_org(client, admin_headers, "acme").status_code == 200
    complete = client.get("/api/v1/auth/setup-status").json()["initial_setup"]
    _break(app, "damaged")

    setup = client.get("/api/v1/auth/setup-status")
    assert setup.status_code == 200, setup.text
    assert setup.json()["initial_setup"]["completed_steps"] == complete["completed_steps"]
    assert setup.json()["your_org"] is None
    # No synthetic-data credential is minted for an org that can't be told.
    registry = app.state.org_registry
    assert stream_credential(registry=registry, secrets=app.state.dfe_secrets) is None
    assert registry.ingest_credentials.list() == []

    named = client.get("/api/v1/system/organisation", headers=admin_headers)
    assert named.json() == {"display_name": None, "name": "acme"}
    moved = client.put(
        "/api/v1/system/organisation",
        headers={**admin_headers, "If-Match": named.headers["ETag"]},
        json={"name": "beta"},
    )
    assert moved.status_code == 200, moved.text
