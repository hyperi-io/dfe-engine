#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_oidc_rp.py
#  Purpose:      OIDC relying-party engine token re-mint, credentials and routes (no mocks)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""OIDC RP unit tests.

Covers the engine token re-mint against a REAL JwtAuthority over a real
scalo.secrets file backend. Claim extraction is tested in
tests/unit/test_auth/test_oidc/test_rp.py. The live
redirect flow (Authlib authorize_redirect / authorize_access_token against an
IdP) is out of scope here and validated against a real dex in integration - no
Authlib network calls are mocked.
"""

import base64
import hashlib
import json
import shutil
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import jwt as pyjwt
import pytest

from dfe_engine.api.v1 import oidc_login
from dfe_engine.auth.jit import JitProvisioner
from dfe_engine.auth.jwt_authority import JwtAuthority
from dfe_engine.auth.oidc.models import OIDCProvider
from dfe_engine.auth.oidc.registry import OIDCProviderRegistry
from dfe_engine.auth.oidc.rp import NormalizedIdentity, build_relying_party
from dfe_engine.auth.scim_mapping import SCIM_SOURCE_PROVIDER
from dfe_engine.auth.sessions import AUTH_TIME_CLAIM
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import SecretsSettings
from tests.support.oidc import serve_provider

ISS = "https://dfe.test/api"


def _authority(path) -> JwtAuthority:
    secrets = build_secrets(SecretsSettings(provider="file", path=str(path)))
    return JwtAuthority(secrets, issuer=ISS)


# -- re-mint: NormalizedIdentity -> engine ES384 token ------------


def test_remint_engine_token_is_es384_and_verifies(tmp_path):
    """A normalized identity re-mints an engine token that is ES384 and verifies."""
    authority = _authority(tmp_path)
    identity = NormalizedIdentity(
        subject="alice@example.com",
        email="alice@example.com",
        groups=["soc", "admins"],
    )

    token = authority.sign(
        {"sub": identity.subject, "email": identity.email, "groups": identity.groups}
    )

    # Header alg is ES384 (the engine is the single ES384 issuer).
    header = pyjwt.get_unverified_header(token)
    assert header["alg"] == "ES384"
    assert header["kid"] == authority.kid

    # Verifies against the same authority and carries the identity claims.
    claims = authority.verify(token)
    assert claims["sub"] == "alice@example.com"
    assert claims["email"] == "alice@example.com"
    assert claims["groups"] == ["soc", "admins"]
    assert claims["iss"] == ISS


def test_remint_empty_groups_roundtrips(tmp_path):
    """Re-mint with no groups still produces a valid engine token."""
    authority = _authority(tmp_path)
    identity = NormalizedIdentity(subject="svc-1", email="", groups=[])
    token = authority.sign(
        {"sub": identity.subject, "email": identity.email, "groups": identity.groups}
    )
    claims = authority.verify(token)
    assert claims["sub"] == "svc-1"
    assert claims["groups"] == []


# -- provider config round-trip (new RP-login fields) -------------


def test_provider_config_roundtrip_new_fields(tmp_path):
    """client_secret_env + scopes persist and reload via the YAML registry."""
    registry = OIDCProviderRegistry(tmp_path / "oidc-providers")
    provider = OIDCProvider(
        type="generic",
        enabled=True,
        issuer="https://idp.example",
        client_id_env="DFE_OIDC_CLIENT_ID",
        client_secret_env="DFE_OIDC_CLIENT_SECRET",
        scopes="openid email profile groups offline_access",
    )
    registry.create("acme", provider)

    reloaded = registry.get("acme")
    assert reloaded is not None
    assert reloaded.client_secret_env == "DFE_OIDC_CLIENT_SECRET"
    assert reloaded.scopes == "openid email profile groups offline_access"
    # Env var NAMES only - no secret material stored in config.
    assert reloaded.client_id_env == "DFE_OIDC_CLIENT_ID"


def test_provider_config_defaults():
    """New RP fields default to sensible values (no secret in config)."""
    provider = OIDCProvider(type="generic", issuer="https://idp.example")
    assert provider.client_secret_env == ""
    assert provider.client_secret_path == ""
    assert provider.scopes == "openid email profile groups"


# -- credential resolution at registration: store before env ------


def _registry_with(tmp_path, **provider_fields) -> OIDCProviderRegistry:
    registry = OIDCProviderRegistry(tmp_path / "oidc-providers")
    registry.create(
        "acme", OIDCProvider(type="generic", issuer="https://idp.example", **provider_fields)
    )
    return registry


def _registered_client(rp, name: str):
    """The Authlib client the RP registered for a provider."""
    return rp._oauth.create_client(name)


def test_rp_prefers_the_stored_secret_over_the_env(tmp_path, monkeypatch):
    """A secret written through the API beats a stale env var of the same name."""
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
    store.put("oidc/acme/client_secret", "from-store")
    monkeypatch.setenv("DFE_OIDC_CLIENT_SECRET", "from-env")
    registry = _registry_with(
        tmp_path,
        client_id="acme-client",
        client_secret_path="oidc/acme/client_secret",
        client_secret_env="DFE_OIDC_CLIENT_SECRET",
    )

    rp = build_relying_party(registry, secrets=store)

    assert rp is not None
    client = _registered_client(rp, "acme")
    assert client.client_id == "acme-client"
    assert client.client_secret == "from-store"


def test_rp_falls_back_to_the_env_when_nothing_is_stored(tmp_path, monkeypatch):
    """An ESO-mounted env var keeps serving a provider with no stored secret."""
    store = build_secrets(SecretsSettings(provider="file", path=str(tmp_path / "secrets")))
    monkeypatch.setenv("DFE_OIDC_CLIENT_ID", "env-client")
    monkeypatch.setenv("DFE_OIDC_CLIENT_SECRET", "from-env")
    registry = _registry_with(
        tmp_path,
        client_id_env="DFE_OIDC_CLIENT_ID",
        client_secret_path="oidc/acme/client_secret",
        client_secret_env="DFE_OIDC_CLIENT_SECRET",
    )

    rp = build_relying_party(registry, secrets=store)

    assert rp is not None
    client = _registered_client(rp, "acme")
    assert client.client_id == "env-client"
    assert client.client_secret == "from-env"


def test_rp_registers_a_provider_with_no_credentials_at_all(tmp_path):
    """A half-configured provider still registers, so the login path can report it."""
    registry = _registry_with(tmp_path)
    rp = build_relying_party(registry, secrets=None)
    assert rp is not None
    assert rp.has_provider("acme")
    assert _registered_client(rp, "acme").client_secret is None


def test_a_provider_file_that_does_not_load_leaves_the_rp_serving_the_others(
    tmp_path, audit_events
):
    """The file quotes its own values in the error, so the log takes none."""
    registry = _registry_with(tmp_path)
    (tmp_path / "oidc-providers" / "broken.yaml").write_text(
        "type: rp-sentinel-7f3a\nissuer: https://idp.example\n", encoding="utf-8"
    )

    rp = build_relying_party(registry, secrets=None)

    assert rp is not None
    assert rp.provider_names() == ["acme"]
    (line,) = [e for e in audit_events if e["event"].startswith("OIDC provider file skipped")]
    assert line["error_type"] == "ValidationError"
    assert "error" not in line
    assert "rp-sentinel-7f3a" not in json.dumps(audit_events, default=str)


# -- PKCE: every login sends an S256 challenge --------------------


def _rp_with_known_idp(registry: OIDCProviderRegistry, name: str):
    """An RP whose Authlib client already holds the IdP's discovery document.

    ``_loaded_at`` is how Authlib marks the document fetched, so nothing here
    reaches the network.
    """
    rp = build_relying_party(registry, secrets=None)
    assert rp is not None
    _registered_client(rp, name).server_metadata.update(
        {
            "issuer": "https://idp.example",
            "authorization_endpoint": "https://idp.example/authorize",
            "token_endpoint": "https://idp.example/token",
            "_loaded_at": time.time(),
        }
    )
    return rp


async def test_the_authorization_url_carries_an_s256_challenge_of_the_kept_verifier(tmp_path):
    registry = _registry_with(tmp_path, client_id="acme-client")
    client = _registered_client(_rp_with_known_idp(registry, "acme"), "acme")

    rv = await client.create_authorization_url("https://dfe.example/api/v1/auth/oidc/acme/callback")
    query = parse_qs(urlsplit(rv["url"]).query)

    digest = hashlib.sha256(rv["code_verifier"].encode("ascii")).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [expected]
    assert len(rv["code_verifier"]) >= 43


@pytest.mark.parametrize(
    ("provider_type", "scope"),
    [
        (
            "google",
            "openid email profile https://www.googleapis.com/auth/cloud-identity.groups.readonly",
        ),
        ("generic", "openid email profile groups"),
    ],
)
async def test_the_authorization_url_asks_for_the_type_default_scopes(
    tmp_path, provider_type, scope
):
    """Google refuses a ``groups`` scope and reads groups with Cloud Identity, so it asks for that instead."""
    registry = OIDCProviderRegistry(tmp_path / "oidc-providers")
    registry.create(
        "idp", OIDCProvider(type=provider_type, issuer="https://idp.example", client_id="c")
    )
    client = _registered_client(_rp_with_known_idp(registry, "idp"), "idp")

    rv = await client.create_authorization_url("https://dfe.example/api/v1/auth/oidc/idp/callback")

    assert parse_qs(urlsplit(rv["url"]).query)["scope"] == [scope]


def test_the_login_route_hands_out_a_pkce_authorization_url(client, app):
    app.state.oidc_provider_registry.create(
        "pkce-idp", OIDCProvider(type="generic", issuer="https://idp.example", client_id="c")
    )
    app.state.oidc_rp = _rp_with_known_idp(app.state.oidc_provider_registry, "pkce-idp")

    resp = client.get("/api/v1/auth/oidc/pkce-idp/login", params={"redirect": "false"})

    assert resp.status_code == 200, resp.text
    query = parse_qs(urlsplit(resp.json()["authorization_url"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"][0]
    assert "code_verifier" not in query


# -- router wiring (real app, no live IdP) ------------------------


def test_login_unknown_provider_404(client):
    """The login route is mounted and the RP is attached: unknown provider -> 404.

    Proves the router wiring + app.state.oidc_rp without a live IdP (no provider
    is registered in the test app, so every provider name is unknown).
    """
    resp = client.get("/api/v1/auth/oidc/nonexistent/login", follow_redirects=False)
    assert resp.status_code == 404


def test_callback_unknown_provider_404(client):
    """The callback route is mounted and 404s for an unregistered provider."""
    resp = client.get("/api/v1/auth/oidc/nonexistent/callback", follow_redirects=False)
    assert resp.status_code == 404


@pytest.fixture(autouse=True)
def _stub_group_linked(request):
    """Register the stub provider and link the g1 every stub login asserts to a group with a role.

    A login is served only for a provider the registry enables, so the stub RP's one
    provider is stored as an RP built from the registry would have found it.
    """
    if "client" not in request.fixturenames:
        return
    # The client starts the app, which is what builds its group store.
    request.getfixturevalue("client")
    app = request.getfixturevalue("app")
    serve_provider(app)
    app.state.group_store.create(
        "stub-viewers", ["data_viewer"], source_provider="stub", source_id="g1"
    )


class _FakeOidcRp:
    """Minimal RP stub for login route tests (no live IdP)."""

    def has_provider(self, name: str) -> bool:
        return name == "stub"

    async def login_redirect(self, provider: str, request, redirect_uri: str):
        from starlette.responses import RedirectResponse

        return RedirectResponse("https://idp.example/authorize", status_code=302)

    async def login_authorization_url(self, provider: str, request, redirect_uri: str) -> str:
        assert provider == "stub"
        assert redirect_uri.endswith("/api/v1/auth/oidc/stub/callback")
        return "https://idp.example/authorize?state=test"

    async def handle_callback(self, provider: str, request) -> NormalizedIdentity:
        return NormalizedIdentity(
            email_verified=True,
            email="stub@example.test",
            groups=["g1"],
            name="Stub User",
            subject="stub-user",
        )


def test_login_redirect_mode_302(client, app):
    app.state.oidc_rp = _FakeOidcRp()
    resp = client.get("/api/v1/auth/oidc/stub/login", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://idp.example/authorize"


def test_login_json_mode_returns_authorization_url(client, app):
    app.state.oidc_rp = _FakeOidcRp()
    resp = client.get("/api/v1/auth/oidc/stub/login?redirect=false")
    assert resp.status_code == 200
    assert resp.json() == {"authorization_url": "https://idp.example/authorize?state=test"}


# -- RP self-heal on an out-of-band registry change ---------------
#
# The CRUD endpoints rebuild the RP on write, which only heals the worker that
# served it. The login path consults the registry before 404ing so a provider
# written by another worker or a gitops sync needs no engine restart.


class _Req:
    """Minimal stand-in for a Starlette Request - the reload path only reads app.state."""

    def __init__(self, app) -> None:
        self.app = app


async def test_reload_picks_up_provider_written_out_of_band(client, app):
    """A provider written straight to the registry dir is usable without a restart."""
    from dfe_engine.api.v1.oidc_login import _reload_rp_if_provider_known

    assert app.state.oidc_rp is not None
    assert not app.state.oidc_rp.has_provider("gitops-added")

    app.state.oidc_provider_registry.create(
        "gitops-added", OIDCProvider(type="generic", issuer="https://idp.example")
    )

    rp = await _reload_rp_if_provider_known(_Req(app), "gitops-added")  # ty: ignore[invalid-argument-type]  # a stand-in request carrying only the app this path reads
    assert rp is not None
    assert rp.has_provider("gitops-added")
    # Rebuilt in place, so the next request sees it too.
    assert app.state.oidc_rp is rp


async def test_reload_ignores_unknown_provider(client, app):
    """A bogus name does NOT rebuild - an unauthenticated caller cannot force churn."""
    from dfe_engine.api.v1.oidc_login import _reload_rp_if_provider_known

    before = app.state.oidc_rp
    assert await _reload_rp_if_provider_known(_Req(app), "no-such-provider") is None  # ty: ignore[invalid-argument-type]  # a stand-in request carrying only the app this path reads
    assert app.state.oidc_rp is before


async def test_reload_ignores_disabled_provider(client, app):
    """A disabled provider stays unusable - the reload is not an enable back door."""
    from dfe_engine.api.v1.oidc_login import _reload_rp_if_provider_known

    app.state.oidc_provider_registry.create(
        "switched-off",
        OIDCProvider(type="generic", issuer="https://idp.example", enabled=False),
    )
    assert await _reload_rp_if_provider_known(_Req(app), "switched-off") is None  # ty: ignore[invalid-argument-type]  # a stand-in request carrying only the app this path reads


async def _served(app, name: str) -> None:
    """Register *name* enabled and rebuild the RP onto it, as a write on this worker would."""
    from dfe_engine.api.v1.oidc_login import _reload_rp_if_provider_known

    app.state.oidc_provider_registry.create(
        name, OIDCProvider(type="generic", issuer="https://idp.example")
    )
    rp = await _reload_rp_if_provider_known(_Req(app), name)  # ty: ignore[invalid-argument-type]  # a stand-in request carrying only the app this path reads
    assert rp is not None
    assert rp.has_provider(name)


@pytest.mark.parametrize("change", ["disabled", "deleted"])
@pytest.mark.parametrize("route", ["login", "callback"])
async def test_a_provider_changed_by_another_replica_refuses_the_next_login(
    client, app, change, route
):
    """The RP still holds the provider, but the shared registry no longer enables it.

    Another worker or replica writing the providers directory changes it without
    rebuilding this one's RP, so each login asks the registry first.
    """
    await _served(app, "elsewhere")
    registry = app.state.oidc_provider_registry
    if change == "disabled":
        registry.update("elsewhere", enabled=False)
    else:
        registry.delete("elsewhere")
    assert app.state.oidc_rp.has_provider("elsewhere")

    resp = client.get(f"/api/v1/auth/oidc/elsewhere/{route}", follow_redirects=False)

    assert resp.status_code == 404, resp.text
    # Rebuilt off the registry, so the stale entry is gone for every later request.
    assert not app.state.oidc_rp.has_provider("elsewhere")


async def test_client_config_stops_offering_sso_once_another_replica_disables_it(
    client, app, admin_headers
):
    await _served(app, "elsewhere")
    assert client.get("/api/v1/config/client", headers=admin_headers).json()["auth_mode"] == "oidc"

    registry = app.state.oidc_provider_registry
    for name, _ in registry.list():
        registry.update(name, enabled=False)
    # The RP was built while they were enabled and still holds them.
    assert app.state.oidc_rp.has_provider("elsewhere")

    assert client.get("/api/v1/config/client", headers=admin_headers).json()["auth_mode"] == "jwt"


def test_login_still_404s_for_a_provider_that_was_never_configured(client):
    """The reload path must not turn an unknown provider into anything but a 404."""
    resp = client.get("/api/v1/auth/oidc/never-configured/login", follow_redirects=False)
    assert resp.status_code == 404


# -- return_to: the console hand-back -----------------------------


def test_validate_return_to_accepts_relative_and_trusted_origins():
    from dfe_engine.api.v1.oidc_login import validate_return_to

    origin = "https://dfe.example"
    cors = ["http://localhost:3000"]
    assert validate_return_to("/login/oidc?callbackUrl=%2Fsources", origin, cors) == (
        "/login/oidc?callbackUrl=%2Fsources"
    )
    assert validate_return_to("https://dfe.example/login/oidc", origin, cors) == (
        "https://dfe.example/login/oidc"
    )
    assert validate_return_to("HTTP://LOCALHOST:3000/login/oidc", origin, cors) == (
        "HTTP://LOCALHOST:3000/login/oidc"
    )


def test_validate_return_to_rejects_other_origins():
    import pytest
    from scalo.api import ProblemError

    from dfe_engine.api.v1.oidc_login import validate_return_to

    origin = "https://dfe.example"
    for bad in (
        "//evil.example/steal",
        "/\\evil.example/steal",
        "/\t/evil.example/steal",
        "/\n/evil.example/steal",
        "/login\\..\\..\\evil",
        "https://dfe.example\\@evil.example/",
        "https://dfe.example\uff0f@evil.example/",
        "https://dfe.example\uff20evil.example/",
        "https://evil.example/steal",
        "javascript:alert(1)",
        "http://localhost:3001/login/oidc",
        "https://dfe.example.evil/login",
    ):
        with pytest.raises(ProblemError) as excinfo:
            validate_return_to(bad, origin, ["http://localhost:3000"])
        assert excinfo.value.status == 400


def test_a_production_posture_trusts_no_localhost_by_default(client, app):
    """The dev servers' origins are neither CORS origins nor a place a token is handed back to."""
    app.state.oidc_rp = _FakeOidcRp()

    login = client.get(
        "/api/v1/auth/oidc/stub/login",
        params={"redirect": "false", "return_to": "http://localhost:3000/login/oidc"},
    )
    preflight = client.options(
        "/api/v1/auth/me",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert app.state.settings.api.cors_origins == []
    assert login.status_code == 400
    assert login.json()["code"] == "invalid_return_to"
    assert "access-control-allow-origin" not in preflight.headers


def test_login_rejects_untrusted_return_to(client, app):
    app.state.oidc_rp = _FakeOidcRp()
    resp = client.get(
        "/api/v1/auth/oidc/stub/login",
        params={"redirect": "false", "return_to": "https://evil.example/"},
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_return_to"


def test_callback_hands_back_to_return_to_with_token_in_fragment(client, app):
    """login?return_to=... then callback -> 303 to return_to#access_token=..."""
    app.state.oidc_rp = _FakeOidcRp()
    # The session cookie is Secure outside dev posture, so the round trip runs over https.
    login = client.get(
        "https://testserver/api/v1/auth/oidc/stub/login",
        params={"redirect": "false", "return_to": "/login/oidc?callbackUrl=%2Fsources"},
    )
    assert login.status_code == 200
    assert "session" in login.cookies

    resp = client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    assert resp.status_code == 303
    location = resp.headers["location"]
    path, _, fragment = location.partition("#")
    assert path == "/login/oidc?callbackUrl=%2Fsources"
    from urllib.parse import parse_qs

    parsed = parse_qs(fragment)
    assert parsed["token_type"] == ["bearer"]
    assert parsed["provider"] == ["stub"]
    claims = pyjwt.decode(parsed["access_token"][0], options={"verify_signature": False})
    assert claims["sub"] == "stub-user"
    assert claims["groups"] == ["g1"]
    # The hand-back is one-shot: the next callback without a login answers JSON.
    again = client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    assert again.status_code == 200
    assert again.json()["subject"] == "stub-user"


def test_callback_without_return_to_answers_json(client, app):
    app.state.oidc_rp = _FakeOidcRp()
    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    assert resp.status_code == 200
    body = resp.json()
    assert body["subject"] == "stub-user"
    assert body["token_type"] == "bearer"
    assert body["access_token"]


def test_callback_token_carries_the_role_the_group_files_resolve(client, app):
    """The claim dfe-hyperdx gates the shipped dashboards on (dfe-engine#387)."""
    from dfe_engine.auth import hyperdx_role

    app.state.oidc_rp = _FakeOidcRp()
    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    claims = pyjwt.decode(resp.json()["access_token"], options={"verify_signature": False})
    assert claims[hyperdx_role.CLAIM] == hyperdx_role.VIEWER

    app.state.group_store.create("g1", ["infra_admin"], members=["stub-user"])
    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    claims = pyjwt.decode(resp.json()["access_token"], options={"verify_signature": False})
    assert claims[hyperdx_role.CLAIM] == hyperdx_role.TEAM_ADMIN


def test_callback_token_of_an_org_scoped_admin_carries_the_member_role(client, app):
    """An admin role bound at one org's scope never changes what every team sees."""
    from dfe_engine.auth import hyperdx_role

    app.state.oidc_rp = _FakeOidcRp()
    app.state.group_store.create("g1", ["admin"], members=["stub-user"], scope="org:acme")
    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    assert resp.status_code == 200, resp.text
    claims = pyjwt.decode(resp.json()["access_token"], options={"verify_signature": False})
    assert claims[hyperdx_role.CLAIM] == hyperdx_role.MEMBER


def test_callback_jit_provisions_account_with_oidc_email(client, app):
    app.state.oidc_rp = _FakeOidcRp()
    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    assert resp.status_code == 200
    account = app.state.account_store.get("stub-user")
    assert account is not None
    assert account.email == "stub@example.test"
    assert account.external is True


def test_callback_jit_provisions_account_with_oidc_name(client, app):
    app.state.oidc_rp = _FakeOidcRp()
    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    assert resp.status_code == 200
    assert app.state.account_store.get("stub-user").name == "Stub User"


class TestCallbackTokenLifetime:
    """The callback reads the clock once. The tests freeze that reading so every expiry is exact."""

    @pytest.fixture
    def now(self, client, app, monkeypatch) -> int:
        # Behind the real clock so a second clock read while signing lands past the cap.
        frozen = int(time.time()) - 10
        monkeypatch.setattr(oidc_login, "time", SimpleNamespace(time=lambda: frozen))
        app.state.oidc_rp = _FakeOidcRp()
        return frozen

    @staticmethod
    def _claims(client, app) -> dict:
        resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)
        assert resp.status_code == 200, resp.text
        return app.state.jwt_authority.verify(resp.json()["access_token"])

    def test_an_oidc_token_never_outlives_the_maximum_session_age(
        self, client, app, api_settings, now
    ):
        api_settings.api.max_session_minutes = 10

        claims = self._claims(client, app)

        assert claims["exp"] - claims[AUTH_TIME_CLAIM] <= 600
        assert (claims["iat"], claims[AUTH_TIME_CLAIM]) == (now, now)

    @pytest.mark.parametrize("shorter_by", [0, 1])
    def test_a_session_cap_at_or_under_the_token_lifetime_is_the_exact_expiry(
        self, client, app, api_settings, now, shorter_by
    ):
        max_session_minutes = api_settings.api.jwt_expire_minutes - shorter_by
        api_settings.api.max_session_minutes = max_session_minutes

        claims = self._claims(client, app)

        assert claims["exp"] == now + max_session_minutes * 60

    def test_a_session_cap_past_the_token_lifetime_does_not_cut_it_short(
        self, client, app, api_settings, now
    ):
        api_settings.api.max_session_minutes = api_settings.api.jwt_expire_minutes + 1

        claims = self._claims(client, app)

        assert claims["exp"] == now + api_settings.api.jwt_expire_minutes * 60


class _SubjectOidcRp(_FakeOidcRp):
    """The same RP stub, asserting whatever subject the test names."""

    def __init__(self, subject: str) -> None:
        self._subject = subject

    async def handle_callback(self, provider: str, request) -> NormalizedIdentity:
        return NormalizedIdentity(
            email_verified=True,
            email="evil@example.test",
            groups=["g1"],
            name="Taken Over",
            subject=self._subject,
        )


class _GroupsOidcRp(_FakeOidcRp):
    """The same RP stub, asserting whatever groups the test names."""

    def __init__(self, groups: list[str]) -> None:
        self._groups = groups

    async def handle_callback(self, provider: str, request) -> NormalizedIdentity:
        return NormalizedIdentity(
            email_verified=True,
            email="stub@example.test",
            groups=self._groups,
            name="Stub User",
            subject="stub-user",
        )


NO_ROLE_MESSAGE = (
    "OIDC login refused: no DFE group with a role is linked to your identity provider "
    "groups. Ask a DFE administrator to link one."
)


def test_callback_refuses_an_identity_whose_groups_link_no_role(client, app, audit_events):
    """The linked DFE groups are the allowlist, so an outsider gets no account and no token."""
    app.state.oidc_rp = _GroupsOidcRp(["unlinked-team"])

    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 401, resp.text
    body = resp.json()
    assert (body["code"], body["detail"]) == ("no_role_granted", NO_ROLE_MESSAGE)
    assert "access_token" not in body
    assert oidc_login.TOKEN_COOKIE not in resp.cookies
    assert app.state.account_store.get("stub-user") is None
    refused = [e for e in audit_events if e["event"] == "auth.jit.login_refused"]
    denied = [e for e in audit_events if e["event"] == "auth.login.denied"]
    assert [(e["user_id"], e["source_provider"], e["reason"]) for e in refused] == [
        ("stub-user", "stub", "no_role_granted")
    ]
    assert [(e["user_id"], e["login_method"], e["reason"]) for e in denied] == [
        ("stub-user", "oidc", "no_role_granted")
    ]
    assert not [e for e in audit_events if e["event"] == "auth.login.success"]
    logged = json.dumps(refused + denied, default=str)
    assert "unlinked-team" not in logged
    assert "stub@example.test" not in logged


@pytest.mark.parametrize("change", ["idp-drops-the-group", "group-loses-its-role"])
def test_callback_refusal_ends_the_sessions_of_the_account(client, app, change):
    """A token issued before the refusal must not read, or renew into, a session for it."""
    app.state.oidc_rp = _GroupsOidcRp(["g1"])
    token = client.get("/api/v1/auth/oidc/stub/callback").json()["access_token"]
    bearer = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/auth/me", headers=bearer).json()["roles"] == ["data_viewer"]

    if change == "idp-drops-the-group":
        app.state.oidc_rp = _GroupsOidcRp(["left-the-team"])
    else:
        app.state.group_store.update("stub-viewers", roles=[])
    refused = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert refused.status_code == 401, refused.text
    assert refused.json()["code"] == "no_role_granted"
    for method, path in [
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/refresh"),
        ("GET", "/api/v1/auth/accounts/me"),
    ]:
        resp = client.request(method, path, headers=bearer)
        assert resp.status_code == 401, (path, resp.text)
        assert resp.json()["code"] == "session_ended", path


CONSOLE_RETURN = "/login/oidc?callbackUrl=%2Fsources&login_nonce=n1"


def _start_browser_login(client) -> None:
    """Start a login the way the console does, with a return_to to hand back to."""
    # The session cookie is Secure outside dev posture, so the round trip runs over https.
    login = client.get(
        "https://testserver/api/v1/auth/oidc/stub/login",
        params={"redirect": "false", "return_to": CONSOLE_RETURN},
    )
    assert login.status_code == 200, login.text


def _break_the_account_store(app) -> None:
    accounts_dir = app.state.account_store._dir
    shutil.rmtree(accounts_dir)
    accounts_dir.write_text("")


@pytest.mark.parametrize(
    ("refusal", "code", "audited"),
    [
        ("no-role", "no_role_granted", ("auth.login.denied", "no_role_granted")),
        ("disabled", "account_disabled", ("auth.login.denied", "account_disabled")),
        ("blocked", "account_blocked", ("auth.login.denied", "account_blocked")),
        ("email-held", "email_held", ("auth.login.denied", "email_held")),
        ("email-untrusted", "email_untrusted", ("auth.login.denied", "email_untrusted")),
        ("local-admin", "unauthorized", ("auth.login.denied", "protected_account")),
        ("store-down", "service_unavailable", ("auth.jit.provision_failed", None)),
    ],
)
def test_a_refused_browser_login_returns_to_the_console_with_the_code(
    client, app, audit_events, refusal, code, audited
):
    """A browser must never land on the callback's JSON, so the refusal goes back to return_to."""
    store = app.state.account_store
    if refusal == "no-role":
        app.state.oidc_rp = _GroupsOidcRp(["unlinked-team"])
    elif refusal in ("disabled", "blocked"):
        app.state.oidc_rp = _SubjectOidcRp("stub-user")
        store.create("stub-user", "", groups=["dfe-viewers"])
        flag = {"enabled": False} if refusal == "disabled" else {"blocked": True}
        store.update(
            "stub-user", external=True, source_provider="stub", subject="stub-user", **flag
        )
    elif refusal == "email-held":
        app.state.oidc_rp = _SubjectOidcRp("new-user")
        store.create("kim", "kim-password-12", email="evil@example.test")
        store.create("kim2", "kim-password-12", email="evil@example.test")
    elif refusal == "email-untrusted":
        app.state.oidc_rp = _SubjectOidcRp("new-user")
        app.state.oidc_provider_registry.update("stub", trusted_email_domains=["other.example"])
    elif refusal == "local-admin":
        app.state.oidc_rp = _SubjectOidcRp("admin")
    else:
        app.state.oidc_rp = _SubjectOidcRp("kim@example.com")
        _break_the_account_store(app)
    _start_browser_login(client)

    resp = client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 303, resp.text
    path, _, fragment = resp.headers["location"].partition("#")
    assert path == CONSOLE_RETURN
    assert parse_qs(fragment) == {"error": [code], "provider": ["stub"]}
    assert oidc_login.TOKEN_COOKIE not in resp.cookies
    assert not [e for e in audit_events if e["event"] == "auth.login.success"]
    # The hand-back changes where the browser goes, never what the audit trail records.
    event, reason = audited
    (recorded,) = [e for e in audit_events if e["event"] == event]
    if reason is not None:
        assert recorded["reason"] == reason
    if refusal == "no-role":
        assert store.get("stub-user") is None


def test_a_hand_back_replaces_any_fragment_return_to_carried(client, app):
    """A second fragment would hide the refusal's code from the console."""
    app.state.oidc_rp = _GroupsOidcRp(["unlinked-team"])
    login = client.get(
        "https://testserver/api/v1/auth/oidc/stub/login",
        params={"redirect": "false", "return_to": "/login/oidc?login_nonce=n1#stale"},
    )
    assert login.status_code == 200, login.text

    resp = client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 303, resp.text
    path, _, fragment = resp.headers["location"].partition("#")
    assert path == "/login/oidc?login_nonce=n1"
    assert parse_qs(fragment) == {"error": ["no_role_granted"], "provider": ["stub"]}


def test_a_callback_for_a_vanished_provider_still_spends_return_to(client, app):
    """A provider disabled between login and callback 404s, and leaves nothing to hand back later."""
    app.state.oidc_rp = _FakeOidcRp()
    _start_browser_login(client)
    registry = app.state.oidc_provider_registry
    registry.update("stub", enabled=False)

    gone = client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    registry.update("stub", enabled=True)
    app.state.oidc_rp = _GroupsOidcRp(["unlinked-team"])
    after = client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert gone.status_code == 404
    assert after.status_code == 401
    assert after.json()["code"] == "no_role_granted"


def test_a_refused_browser_login_spends_its_return_to(client, app):
    """The hand-back is one-shot whether the login is admitted or refused."""
    app.state.oidc_rp = _GroupsOidcRp(["unlinked-team"])
    _start_browser_login(client)

    first = client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)
    again = client.get("https://testserver/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert first.status_code == 303
    assert again.status_code == 401
    assert again.json()["code"] == "no_role_granted"


def test_a_failed_idp_exchange_returns_to_the_console_with_no_reason(client, app, audit_events):
    """The IdP's own error text never reaches the fragment, only the engine's code."""
    app.state.oidc_provider_registry.update("stub", client_id="c")
    app.state.oidc_rp = _rp_with_known_idp(app.state.oidc_provider_registry, "stub")
    _start_browser_login(client)

    resp = client.get(
        "https://testserver/api/v1/auth/oidc/stub/callback",
        params={"error": "access_denied", "error_description": f"{CALLBACK_SENTINEL} said no"},
        follow_redirects=False,
    )

    assert resp.status_code == 303, resp.text
    path, _, fragment = resp.headers["location"].partition("#")
    assert path == CONSOLE_RETURN
    assert parse_qs(fragment) == {"error": ["unauthorized"], "provider": ["stub"]}
    assert CALLBACK_SENTINEL not in resp.headers["location"]
    (denied,) = [e for e in audit_events if e["event"] == "auth.login.denied"]
    assert denied["reason"] == "access_denied"


def test_callback_refuses_an_idp_asserting_the_local_admin(client, app):
    """dfe-engine#419: the refusal is a 401, never a logged warning plus a token."""
    app.state.oidc_rp = _SubjectOidcRp("admin")
    store = app.state.account_store
    # The bootstrap already seeded it -- this is the account the IdP reached.
    before = store.get("admin")
    assert before is not None

    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 401
    assert "access_token" not in resp.json()
    admin = store.get("admin")
    assert admin.groups == before.groups
    assert admin.email == before.email
    assert admin.updated_at == before.updated_at
    assert admin.external is False


def test_callback_refuses_an_idp_asserting_a_local_account(client, app):
    app.state.oidc_rp = _SubjectOidcRp("bob")
    store = app.state.account_store
    store.create("bob", "localpass", groups=["dfe-viewers"], email="bob@dfe.local")

    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 401
    assert "access_token" not in resp.json()
    assert store.get("bob").email == "bob@dfe.local"


def test_callback_matches_a_scim_user_on_its_exact_identity(client, app, admin_headers):
    """A refused sign-in gets the plain 401, and setting externalId to the subject admits it."""
    store = app.state.account_store
    app.state.jit_provisioner = JitProvisioner(
        store, app.state.group_store, source_provider_bindings={SCIM_SOURCE_PROVIDER: "stub"}
    )
    app.state.oidc_rp = _SubjectOidcRp("jane@corp.com")
    user = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "userName": "jane-corp-com",
    }
    created = client.post("/api/v1/scim/v2/Users", json=user, headers=admin_headers)
    assert created.status_code == 201, created.text

    refused = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert refused.status_code == 401, refused.text
    assert refused.json()["code"] == "unauthorized"
    assert refused.json()["detail"] == "OIDC login refused"
    assert oidc_login.TOKEN_COOKIE not in refused.cookies
    assert store.get("jane-corp-com").subject == ""

    confirmed = client.put(
        "/api/v1/scim/v2/Users/jane-corp-com",
        json={**user, "externalId": "jane@corp.com"},
        headers=admin_headers,
    )
    assert confirmed.status_code == 200, confirmed.text
    admitted = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert admitted.status_code == 200, admitted.text
    assert store.get("jane-corp-com").subject == "jane@corp.com"


def test_callback_refuses_a_subject_in_the_api_key_namespace(client, app):
    """A token with sub apikey:<name> takes that key's groups, so the IdP never mints one."""
    app.state.api_key_store.create("ci", groups=["dfe-admins"])
    app.state.oidc_rp = _SubjectOidcRp("apikey:ci")

    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 401, resp.text
    assert "access_token" not in resp.json()
    assert app.state.account_store.get("apikey-ci") is None


def test_callback_refuses_a_disabled_external_account(client, app):
    app.state.oidc_rp = _SubjectOidcRp("stub-user")
    store = app.state.account_store
    store.create("stub-user", "", groups=["dfe-viewers"])
    store.update(
        "stub-user", external=True, source_provider="stub", subject="stub-user", enabled=False
    )

    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 401
    assert "access_token" not in resp.json()
    assert resp.json()["detail"] == "Account disabled"
    assert store.get("stub-user").last_login_at == ""


def test_callback_refuses_a_blocked_external_account(client, app):
    app.state.oidc_rp = _SubjectOidcRp("stub-user")
    store = app.state.account_store
    store.create("stub-user", "", groups=["dfe-viewers"])
    store.update(
        "stub-user", blocked=True, external=True, source_provider="stub", subject="stub-user"
    )

    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 401
    assert "access_token" not in resp.json()
    assert resp.json()["detail"] == "Account blocked"
    assert store.get("stub-user").last_login_at == ""


@pytest.mark.parametrize("subject", ["@@@", "a" * 129], ids=["empty-stem", "too-long"])
def test_callback_refuses_a_subject_that_names_no_account(client, app, audit_events, subject):
    """No account means nothing to disable, so no token is minted."""
    app.state.oidc_rp = _SubjectOidcRp(subject)

    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 401, resp.text
    assert "access_token" not in resp.json()
    denied = [e for e in audit_events if e["event"] == "auth.login.denied"]
    assert [(e["user_id"], e["reason"]) for e in denied] == [(subject, "unusable_subject")]
    assert not [e for e in audit_events if e["event"] == "auth.jit.provision_failed"]


def test_callback_refuses_a_login_the_account_store_cannot_record(client, app, audit_events):
    accounts_dir = app.state.account_store._dir
    _break_the_account_store(app)
    app.state.oidc_rp = _SubjectOidcRp("kim@example.com")

    resp = client.get("/api/v1/auth/oidc/stub/callback", follow_redirects=False)

    assert resp.status_code == 503, resp.text
    assert resp.json()["code"] == "service_unavailable"
    assert "access_token" not in resp.json()
    failed = [e for e in audit_events if e["event"] == "auth.jit.provision_failed"]
    assert [e["user_id"] for e in failed] == ["kim@example.com"]
    # The class of the failure, not its text.
    assert [e["error_type"] for e in failed] == ["AccountExistsError"]
    assert "error" not in failed[0]
    assert not [e for e in audit_events if e["event"] == "auth.login.denied"]
    # No line, the operational one included, carries the exception or the store path it names.
    logged = json.dumps(audit_events, default=str)
    assert "Account already exists" not in logged
    assert str(accounts_dir) not in logged


def test_a_provider_file_that_does_not_load_is_logged_by_class_not_text(client, app, audit_events):
    """The validation text quotes the file's values, so only the failure's class reaches the log."""
    registry = app.state.oidc_provider_registry
    registry._path("broken-idp").write_text("type: sentinel-type-4411\n", encoding="utf-8")

    resp = client.get("/api/v1/auth/oidc/broken-idp/login", follow_redirects=False)

    assert resp.status_code == 404, resp.text
    (line,) = [e for e in audit_events if e["event"] == "OIDC provider registry read failed"]
    assert "error" not in line
    assert line["error_type"] == "ValidationError"
    assert "sentinel-type-4411" not in json.dumps(audit_events, default=str)


CALLBACK_SENTINEL = "callback.sentinel.9c1e"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("access_denied", "access_denied"),
        ("login_required", "login_required"),
        ("attacker_chosen.reason-1", "unrecognised"),
        (f"user {CALLBACK_SENTINEL} may not sign in", "unrecognised"),
    ],
    ids=["a-code", "an-oidc-code", "a-code-the-caller-chose", "prose-in-the-code-slot"],
)
def test_a_refused_callback_records_the_oauth_code_never_the_description(
    client, app, audit_events, error, reason
):
    """The callback's own query string reaches Authlib's error, so only a code the specs define is kept."""
    app.state.oidc_provider_registry.create(
        "idp", OIDCProvider(type="generic", issuer="https://idp.example", client_id="c")
    )
    app.state.oidc_rp = _rp_with_known_idp(app.state.oidc_provider_registry, "idp")

    resp = client.get(
        "/api/v1/auth/oidc/idp/callback",
        params={"error": error, "error_description": f"{CALLBACK_SENTINEL} is unknown"},
        follow_redirects=False,
    )

    assert resp.status_code == 401, resp.text
    assert CALLBACK_SENTINEL not in json.dumps(audit_events, default=str)
    (denied,) = [e for e in audit_events if e["event"] == "auth.login.denied"]
    assert denied["reason"] == reason
    (failed,) = [e for e in audit_events if e["event"] == "OIDC callback failed"]
    assert failed["error_type"] == "OAuthError"
    assert failed["code"] == reason
