"""Shared fixtures for API tests.

Uses FastAPI TestClient with tmp_path isolation for registries.
Auth stores are bootstrapped via bootstrap_auth() with test accounts.
"""

import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from common.hunt_files import store_rule_file
from fastapi.testclient import TestClient

from dfe_engine.api.app import create_app
from dfe_engine.api.deps import _registries
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.governance.ch import reconciler
from dfe_engine.hunts.rule_creation_service import RuleCreationService
from dfe_engine.kafka.topics import TopicAdmin
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.query.executor import ViewExecutor
from dfe_engine.settings import (
    APISettings,
    AuthSettings,
    ClickHouseResilienceSettings,
    ClickHouseSettings,
    DFESettings,
    HuntsSettings,
    LocalAuthSettings,
    SchemasSettings,
    SecretsSettings,
    ServicesSettings,
    SourceSettings,
)
from tests.support.accounts import admin_on_its_own_password, session_token
from tests.support.core_sources import write_landing_definition
from tests.support.reauth import waive_reauth
from tests.support.results_tables import ResultsTables
from tests.unit.test_query.view_fakes import OneViewCatalog, RecordingClient, view_definition

# The admin password these fixtures inject, as a deployment's secret store would.
ADMIN_PASSWORD = "test-admin-pw"
# The break-glass password the recovery_accounts fixture seeds, standing in for the
# hash a deployment commits to its deploy repo.
BREAKGLASS_PASSWORD = "test-breakglass-pw"


@pytest.fixture
def api_settings(tmp_path: Path) -> DFESettings:
    """Minimal DFESettings for API tests with tmp_path isolation."""
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    services_dir = tmp_path / "services"
    services_dir.mkdir()
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    hunts_dir = tmp_path / "hunts"
    hunts_dir.mkdir()
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    # Stands in for the image-baked schema seed: without it the app seeds no
    # landing source, and every test that expects `main` to exist fails.
    write_landing_definition(schemas_dir=schemas_dir)
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()

    return DFESettings(
        config_dir=str(tmp_path),
        # API unit tests are hermetic - they exercise the API/auth layer over
        # tmp_path YAML stores and never touch the data plane. Skip the startup
        # ClickHouse table bootstrap so the app lifespan does not block on a
        # ClickHouse connection (integration tests use the real tiered ch fixture).
        clickhouse=ClickHouseSettings(bootstrap_tables=False),
        source=SourceSettings(sources_dir=str(sources_dir)),
        services=ServicesSettings(config_yaml_dir=str(services_dir)),
        schemas=SchemasSettings(schemas_dir=str(schemas_dir)),
        hunts=HuntsSettings(rules_dir=str(rules_dir), hunt_dir=str(hunts_dir)),
        auth=AuthSettings(
            enabled=True,
            auth_dir=str(auth_dir),
            # Simulate the Envoy-fronted production deployment: trust the
            # X-Oidc-* identity headers (auth Path 1). Production default is off.
            trust_proxy_auth_headers=True,
            # These fixtures run the production posture, which refuses to start on
            # the shipped admin password -- so inject one, as a deployment does.
            local=LocalAuthSettings(admin_password=ADMIN_PASSWORD),
        ),
        secrets=SecretsSettings(provider="file", path=str(secrets_dir)),
        api=APISettings(
            jwt_secret="test-secret-key-for-unit-tests-hmac32",
            jwt_expire_minutes=30,
        ),
    )


# The org names the hunt tests send as customers.
CUSTOMER_ORGS = ("org_a", "org_b", "test-org", "c", "acme")


@pytest.fixture
def customer_orgs(api_settings: DFESettings) -> tuple[str, ...]:
    """Register the hunt tests' customer orgs, each declaring no tenant ids of its own.

    The registry is files under ``config_dir``, so the app reads them whenever it starts.
    """
    registry = OrgRegistry(Path(api_settings.config_dir) / "orgs")
    for name in CUSTOMER_ORGS:
        registry.create(name)
    return CUSTOMER_ORGS


# The sources the rule tests save against, beside the seeded landing source `main`.
RULE_SOURCES = ("windows-audit", "events", "cisco-ios")


@pytest.fixture
def rule_sources(client: TestClient) -> tuple[str, ...]:
    """Register the sources a rule write must name. Depends on ``client``, which builds the registry."""
    for name in RULE_SOURCES:
        _registries["source"].save_source(
            {
                "source": name,
                "enabled": True,
                "match": {"field": "tags.collector.type", "value": name},
                "schema": {"engine": "MergeTree"},
            }
        )
    return RULE_SOURCES


@pytest.fixture
def certutil_rule(client: TestClient, api_settings: DFESettings) -> None:
    """Store the ``certutil`` rule file, which a hunt write refuses to name until it exists."""
    store_rule_file(Path(api_settings.hunts.rules_dir), "certutil")


@pytest.fixture
def results_tables(monkeypatch) -> ResultsTables:
    """The ClickHouse every hunt and rule check reads, holding the core detection table."""
    tables = ResultsTables()
    monkeypatch.setattr(RuleCreationService, "_query_client", lambda _self: tables)
    monkeypatch.setattr(reconciler, "fence_tables", tables.fence)
    return tables


@pytest.fixture
def reader(app, client: TestClient) -> RecordingClient:
    """The tenant-isolated view ``analytics/events``, over a client recording what it binds."""
    recording = RecordingClient()
    app.state.view_executor = ViewExecutor(
        restricted_client=recording,
        catalog=OneViewCatalog(view_definition()),  # ty: ignore[invalid-argument-type]  # a stand-in catalog serving one view
        database="dfe",
    )
    return recording


@pytest.fixture
def app(api_settings: DFESettings):
    """Create a FastAPI app with test settings.

    After creation, bootstrap auth with test accounts so the login
    endpoint works against store-backed accounts.
    """
    application = create_app(settings=api_settings)
    waive_reauth(application)

    # The lifespan will call bootstrap_auth, but we need to also seed
    # extra test accounts (operator, viewer) that aren't created by
    # the default bootstrap (which only seeds admin).
    # We do this inside the TestClient context (after lifespan runs).
    yield application
    # Cleanup registries after test
    _registries.clear()


@pytest.fixture
def client(app, api_settings: DFESettings) -> Iterator[TestClient]:
    """TestClient with lifespan events (registries bootstrapped)."""
    with TestClient(app, raise_server_exceptions=False) as c:
        # The lifespan issues admin ADMIN_PASSWORD with a forced change. Clear the
        # change, then add the operator and viewer accounts.
        account_store = app.state.account_store
        group_store = app.state.group_store

        admin_on_its_own_password(app)

        # Create operator account (data_analyst + infra_admin)
        if account_store.get("operator") is None:
            account_store.create(
                "operator",
                "test-operator-pw",
                groups=["dfe-analysts", "dfe-infra"],
            )
            group_store.add_member("dfe-analysts", "operator")
            group_store.add_member("dfe-infra", "operator")

        # Create viewer account (read-only API tests via dfe-viewers group roles)
        if account_store.get("viewer") is None:
            account_store.create(
                "viewer",
                "test-viewer-pw",
                groups=["dfe-viewers"],
            )
            group_store.add_member("dfe-viewers", "viewer")
        group_store.update(
            "dfe-viewers",
            roles=["infra_viewer", "data_analyst_viewer", "data_viewer"],
        )

        yield c


@pytest.fixture
def recovery_accounts(app, client):
    """Both recovery credentials in the store, in the group carrying the admin role.

    These fixtures run without gitops, so the boot seed creates ``admin`` but no
    break-glass account -- there is nowhere durable to hold its hash. Depends on
    ``client`` because the stores are built by the lifespan it enters. Returns the
    app, so a test reads the stores back through ``recovery_accounts.state``.
    """
    from dfe_engine.auth.accounts import Account, hash_password
    from dfe_engine.auth.breakglass import GROUP, USERNAME

    app.state.account_store.put(
        Account(
            username=USERNAME,
            # A real bcrypt hash: verify_password raises on an invalid salt, and
            # the reset-password route checks the candidate against it.
            password_hash=hash_password(BREAKGLASS_PASSWORD),
            enabled=True,
            groups=[GROUP],
        )
    )
    app.state.group_store.add_member(GROUP, USERNAME)
    return app


@pytest.fixture
def admin_token(app, client: TestClient, api_settings: DFESettings) -> str:
    """JWT token for admin user, on the session its account holds once the app is up."""
    return session_token(
        app, api_settings, {"sub": "admin", "org_id": "test-org", "roles": ["admin"]}
    )


@pytest.fixture
def viewer_token(app, client: TestClient, api_settings: DFESettings) -> str:
    """JWT token for viewer user (read-only).

    Claims may be stale. get_current_user resolves roles from dfe-viewers membership.
    """
    return session_token(
        app,
        api_settings,
        {
            "sub": "viewer",
            "org_id": "test-org",
            "roles": ["data_viewer"],
            "groups": ["dfe-viewers"],
        },
    )


@pytest.fixture
def admin_headers(admin_token: str) -> dict[str, str]:
    """Authorization headers for admin user."""
    return {"Authorization": f"Bearer {admin_token}"}


@pytest.fixture
def viewer_headers(viewer_token: str) -> dict[str, str]:
    """Authorization headers for viewer user."""
    return {"Authorization": f"Bearer {viewer_token}"}


@pytest.fixture
def operator_token(app, client: TestClient, api_settings: DFESettings) -> str:
    """JWT for operator (data_analyst + infra_admin via group membership).

    infra_admin grants group:* but NOT role:* - so operator can manage groups
    yet cannot assign roles it does not itself hold. Roles resolve from group
    membership, so the claim here only carries the subject.
    """
    return session_token(
        app, api_settings, {"sub": "operator", "org_id": "test-org", "roles": ["infra_admin"]}
    )


@pytest.fixture
def operator_headers(operator_token: str) -> dict[str, str]:
    """Authorization headers for operator (group:write, not role:write)."""
    return {"Authorization": f"Bearer {operator_token}"}


@pytest.fixture
def sample_source() -> dict:
    """A minimal valid source definition for testing."""
    return {
        "source": "test-source",
        "display_name": "Test Source",
        "description": "A test data source",
        "enabled": True,
        "match": {"field": "tags.collector.type", "value": "test_source"},
        "header": {"type": "timeseries", "version": "1.0.0"},
        "schema_config": {"engine": "MergeTree"},
    }


@pytest.fixture
def dead_broker() -> Iterator[str]:
    """A broker address on this host that refuses every connection."""
    # Bound and never listening, so nothing else can take the port while the test runs.
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        yield f"127.0.0.1:{held.getsockname()[1]}"


@pytest.fixture
def hold_topic_listing(monkeypatch) -> Iterator[Callable[[], SimpleNamespace]]:
    """Call it to hold every topic listing from then on until ``release`` is set.

    A listing nobody released goes ahead after 60 s and is noted in ``gave_up``.
    """
    held = SimpleNamespace(reached=threading.Event(), release=threading.Event(), gave_up=[])
    listing = TopicAdmin.list_topic_names

    def list_when_released(admin: TopicAdmin, **kwargs):
        held.reached.set()
        if not held.release.wait(60):
            held.gave_up.append(True)
        return listing(admin, **kwargs)

    def hold() -> SimpleNamespace:
        monkeypatch.setattr(TopicAdmin, "list_topic_names", list_when_released)
        return held

    yield hold
    held.release.set()


@pytest.fixture
def refusing_clickhouse(api_settings, monkeypatch):
    """A ClickHouse that refuses every connection, behind a 60s data-plane budget."""
    api_settings.clickhouse = api_settings.clickhouse.model_copy(
        update={
            "host": "127.0.0.1",
            "port": 1,
            "secure": False,
            "resilience": ClickHouseResilienceSettings(budget_seconds=60.0),
            "interactive_budget_seconds": 1.0,
        }
    )
    # The manager reads its resilience from the process settings.
    monkeypatch.setattr("dfe_engine.settings._settings", api_settings)
    ClickHouseManager.reset_instance()
    yield
    ClickHouseManager.reset_instance()
