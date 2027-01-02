"""Tests for DFE settings, particularly DFE_CONFIG_DIR resolution."""

import os
from typing import Any

import pytest
from pydantic import ValidationError
from scalo.crypto import CryptoProfile

from dfe_engine.settings import (
    APISettings,
    AuthSettings,
    DFESettings,
    DirectSqlSettings,
    FeedsSettings,
    HuntsSettings,
    WecSettings,
    load_settings,
    parse_hosted_instances,
    reset_settings,
)
from dfe_engine.transport import SourceTransport
from dfe_engine.yaml_utils import yaml_dump_string


@pytest.fixture(autouse=True)
def _clean_settings():
    """Reset global settings after each test."""
    reset_settings()
    yield
    reset_settings()


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch, tmp_path):
    """Isolate settings tests from a populated developer .env.

    tests/conftest.py loads the project .env with override=True, so a real .env
    (CH host, DFE_ENGINE_ENV=dev, a jwt secret, ...) leaks into os.environ and breaks the
    default / fallback / production-guard assertions here. Strip every DFE_* and
    legacy CLICKHOUSE_* var so each test controls exactly the environment it sets.

    Scrubbing os.environ alone is not enough: ``load_settings()`` calls
    ``load_env_files()``, which re-reads ``./.env`` from the cwd on every call
    and repopulates what was just deleted -- so also run from an empty dir.

    The posture goes back afterwards. With nothing set, the shipped defaults are
    env "production" and auth on with the placeholder jwt_secret, which
    ``DFESettings`` rejects by design -- correct for a deployment, useless for the
    forty-odd tests here that call ``load_settings()`` to check an unrelated field
    mapping. Tests that DO exercise the posture set DFE_ENGINE_ENV themselves or build
    ``DFESettings`` directly, and both override this.
    """
    for key in list(os.environ):
        if key.startswith(("DFE_", "CLICKHOUSE_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DFE_ENGINE_ENV", "test")
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def config_dir(tmp_path):
    """Create a temporary config directory with expected subdirs."""
    for subdir in ("services", "sources", "hunts", "rules"):
        (tmp_path / subdir).mkdir()
    return str(tmp_path)


def _clear_registry_path_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip path overrides so tests/conftest .env cannot shadow DFE_CONFIG_DIR."""
    for key in (
        "DFE_ENGINE_SOURCES_DIR",
        "DFE_ENGINE_SERVICES_CONFIG_YAML_DIR",
        "DFE_ENGINE_HUNTS_DIR",
        "DFE_ENGINE_FIELDMAPS_DIR",
    ):
        monkeypatch.delenv(key, raising=False)


class TestConfigDir:
    def test_config_dir_resolves_services_dir(self, config_dir, monkeypatch):
        _clear_registry_path_env(monkeypatch)
        monkeypatch.setenv("DFE_CONFIG_DIR", config_dir)
        settings = load_settings()
        assert settings.services.config_yaml_dir == os.path.join(config_dir, "services")

    def test_config_dir_resolves_sources_dir(self, config_dir, monkeypatch):
        _clear_registry_path_env(monkeypatch)
        monkeypatch.setenv("DFE_CONFIG_DIR", config_dir)
        settings = load_settings()
        assert settings.source.sources_dir == os.path.join(config_dir, "sources")

    def test_config_dir_resolves_hunts_dir(self, config_dir, monkeypatch):
        _clear_registry_path_env(monkeypatch)
        monkeypatch.setenv("DFE_CONFIG_DIR", config_dir)
        settings = load_settings()
        assert settings.hunts.hunt_dir == os.path.join(config_dir, "hunts")

    def test_config_dir_resolves_api_rules_dir(self, config_dir, monkeypatch):
        _clear_registry_path_env(monkeypatch)
        monkeypatch.setenv("DFE_CONFIG_DIR", config_dir)
        settings = load_settings()
        assert settings.hunts.rules_dir == os.path.join(config_dir, "rules")

    def test_config_dir_stored_on_settings(self, config_dir, monkeypatch):
        _clear_registry_path_env(monkeypatch)
        monkeypatch.setenv("DFE_CONFIG_DIR", config_dir)
        settings = load_settings()
        assert settings.config_dir == config_dir

    def test_specific_var_overrides_config_dir(self, config_dir, monkeypatch, tmp_path):
        """Individual env vars take precedence over DFE_CONFIG_DIR subdirectories."""
        custom_sources = str(tmp_path / "custom-sources")
        _clear_registry_path_env(monkeypatch)
        monkeypatch.setenv("DFE_CONFIG_DIR", config_dir)
        monkeypatch.setenv("DFE_ENGINE_SOURCES_DIR", custom_sources)
        settings = load_settings()
        # sources_dir should use the specific override
        assert settings.source.sources_dir == custom_sources
        # other dirs should still resolve from config_dir
        assert settings.services.config_yaml_dir == os.path.join(config_dir, "services")

    def test_no_config_dir_leaves_defaults(self, monkeypatch):
        """Without DFE_CONFIG_DIR, registry dirs use their defaults (empty string)."""
        monkeypatch.delenv("DFE_CONFIG_DIR", raising=False)
        _clear_registry_path_env(monkeypatch)
        settings = load_settings()
        assert settings.config_dir == ""
        assert settings.source.sources_dir == ""
        assert settings.services.config_yaml_dir == ""


class TestDefaultSettings:
    def test_load_defaults(self):
        settings = load_settings()
        assert isinstance(settings, DFESettings)
        assert settings.clickhouse.host == "localhost"
        # The client is HTTP-only, so the default has to be the HTTP port.
        assert settings.clickhouse.port == 8123


class TestEnvOverrides:
    """Test env var overrides for the config cascade in load_settings()."""

    @pytest.mark.parametrize(
        ("name", "value", "field", "expected"),
        [
            ("DFE_ENGINE_CLICKHOUSE_HOST", "ch.example.com", "clickhouse.host", "ch.example.com"),
            ("DFE_ENGINE_CLICKHOUSE_PORT", "9000", "clickhouse.port", 9000),
            ("DFE_ENGINE_CLICKHOUSE_USERNAME", "admin", "clickhouse.username", "admin"),
            ("DFE_ENGINE_CLICKHOUSE_DATABASE", "analytics", "clickhouse.database", "analytics"),
            ("DFE_ENGINE_CLICKHOUSE_SECURE", "true", "clickhouse.secure", True),
            ("DFE_ENGINE_CLICKHOUSE_SECURE", "false", "clickhouse.secure", False),
            ("DFE_ENGINE_CLICKHOUSE_CONNECTIONS_MAX", "20", "clickhouse.connections_max", 20),
            ("DFE_ENGINE_CLICKHOUSE_DEFAULT_TTL_DAYS", "30", "clickhouse.default_ttl_days", 30),
            ("DFE_ENGINE_API_HOST", "127.0.0.1", "api.host", "127.0.0.1"),
            ("DFE_ENGINE_API_PORT", "9090", "api.port", 9090),
            (
                "DFE_ENGINE_API_JWT_SECRET",
                "super-secret-hmac-key-at-least-32-bytes",
                "api.jwt_secret",
                "super-secret-hmac-key-at-least-32-bytes",
            ),
            (
                "DFE_ENGINE_API_FORWARDED_ALLOW_IPS",
                "10.42.0.0/16",
                "api.forwarded_allow_ips",
                "10.42.0.0/16",
            ),
            (
                "DFE_ENGINE_API_ELASTIC_CONVERTER_MAX_UPLOAD_BYTES",
                "1048576",
                "api.elastic_converter_max_upload_bytes",
                1048576,
            ),
            (
                "DFE_ENGINE_API_ELASTIC_CONVERTER_READ_CHUNK_SIZE",
                "32768",
                "api.elastic_converter_read_chunk_size",
                32768,
            ),
            (
                "DFE_ENGINE_API_ELASTIC_CONVERTER_CONTENT_LENGTH_SLACK_BYTES",
                "65536",
                "api.elastic_converter_content_length_slack_bytes",
                65536,
            ),
            (
                "DFE_ENGINE_RECOVERY_EMAIL",
                "ops@example.com",
                "auth.local.recovery_email",
                "ops@example.com",
            ),
            ("DFE_ENGINE_HYPERDX_ENABLED", "true", "hyperdx.enabled", True),
            (
                "DFE_ENGINE_HYPERDX_BASE_URL",
                "http://hdx:8080",
                "hyperdx.base_url",
                "http://hdx:8080",
            ),
            (
                "DFE_ENGINE_HYPERDX_CA_CERT",
                "/etc/dfe-tls/ca.crt",
                "hyperdx.ca_cert",
                "/etc/dfe-tls/ca.crt",
            ),
            ("DFE_ENGINE_API_TLS_PROFILE", "cnsa2", "api.tls.profile", CryptoProfile.CNSA2),
            (
                "DFE_ENGINE_API_TLS_CA_FILES",
                "/etc/dfe-tls/ca.crt, /etc/dfe-tls/peer-ca.crt",
                "api.tls.ca_files",
                ["/etc/dfe-tls/ca.crt", "/etc/dfe-tls/peer-ca.crt"],
            ),
            ("DFE_ENGINE_CLICKHOUSE_PASSWORD", "secret123", "clickhouse.password", "secret123"),
            ("DFE_ENGINE_API_JWT_EXPIRE_MINUTES", "60", "api.jwt_expire_minutes", 60),
            ("DFE_ENGINE_HUNTS_DIR", "/custom/hunts", "hunts.hunt_dir", "/custom/hunts"),
            (
                "DFE_ENGINE_FIELDMAPS_DIR",
                "/custom/fieldmaps",
                "fieldmap.fieldmaps_dir",
                "/custom/fieldmaps",
            ),
            ("DFE_ENGINE_DEPLOYMENT_PROFILE", " mesh ", "deployment.profile", "mesh"),
            ("DFE_ENGINE_UI_VERSION", "v1.5.1", "ui_version", "v1.5.1"),
            ("DFE_ENGINE_STACK_RESOLVE", "false", "stack_resolve", False),
            (
                "DFE_ENGINE_STACK_APP_VERSIONS",
                '{"dfe-loader": "v1.18.75", "dfe-receiver": "v1.15.71"}',
                "stack_app_versions",
                {"dfe-loader": "v1.18.75", "dfe-receiver": "v1.15.71"},
            ),
            (
                "DFE_ENGINE_STACK_MANIFEST_REPOSITORY",
                "registry.example/org/dfe-stack-manifest",
                "stack_manifest_repository",
                "registry.example/org/dfe-stack-manifest",
            ),
            (
                "DFE_ENGINE_STACK_RESOLVE_REQUEST_TIMEOUT_SECONDS",
                "2.5",
                "stack_resolve_request_timeout_seconds",
                2.5,
            ),
            (
                "DFE_ENGINE_STACK_RESOLVE_BUDGET_SECONDS",
                "12",
                "stack_resolve_budget_seconds",
                12.0,
            ),
            (
                "DFE_ENGINE_SERVICES_CONFIG_YAML_DIR",
                "/custom/svc",
                "services.config_yaml_dir",
                "/custom/svc",
            ),
            ("DFE_ENGINE_SOURCES_DIR", "/custom/sources", "source.sources_dir", "/custom/sources"),
            (
                "DFE_ENGINE_HUNTS_ALERT_DESTINATIONS_DIR",
                "/data/alert-destinations",
                "hunts.alert_destinations_dir",
                "/data/alert-destinations",
            ),
        ],
    )
    def test_env_sets_field(self, monkeypatch, name, value, field, expected):
        monkeypatch.setenv(name, value)
        node = load_settings()
        for part in field.split("."):
            node = getattr(node, part)
        assert node == expected

    def test_clickhouse_data_database_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_DATABASE", "default")
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_DATA_DATABASE", "dfe")
        settings = load_settings()
        assert settings.clickhouse.data_database == "dfe"
        assert settings.clickhouse.effective_data_database == "dfe"

    def test_one_database_holds_everything(self, monkeypatch):
        """There is ONE database setting, and telemetry is not a second one.

        The otel, hunts and internal databases were separate knobs naming the
        same place. A rename had to be applied to each or the grants and the
        tables disagreed.
        """
        monkeypatch.delenv("DFE_ENGINE_CLICKHOUSE_DATA_DATABASE", raising=False)
        clickhouse = load_settings().clickhouse
        assert clickhouse.effective_data_database == "dfe"
        for gone in ("otel_database", "hunts_database", "internal_database"):
            assert not hasattr(clickhouse, gone)

    def test_renaming_the_database_moves_everything(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_DATA_DATABASE", "telemetry")
        assert load_settings().clickhouse.effective_data_database == "telemetry"

    def test_e2e_server_env_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_ENV", "test")
        monkeypatch.setenv("DFE_ENGINE_E2E_SERVER", "true")
        settings = load_settings()
        assert settings.e2e_server is True

    def test_effective_data_database_defaults_to_dfe(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_DATABASE", "analytics")
        monkeypatch.delenv("DFE_ENGINE_CLICKHOUSE_DATA_DATABASE", raising=False)
        settings = load_settings()
        assert settings.clickhouse.data_database == "dfe"
        assert settings.clickhouse.effective_data_database == "dfe"

    def test_effective_data_database_falls_back_when_emptied(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_DATABASE", "analytics")
        settings = load_settings()
        settings.clickhouse.data_database = ""
        assert settings.clickhouse.effective_data_database == "analytics"

    def test_clickhouse_default_ttl_days_ships_at_ninety(self, monkeypatch):
        monkeypatch.delenv("DFE_ENGINE_CLICKHOUSE_DEFAULT_TTL_DAYS", raising=False)
        settings = load_settings()
        assert settings.clickhouse.default_ttl_days == 90

    def test_clickhouse_default_ttl_days_refuses_a_negative(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_DEFAULT_TTL_DAYS", "-1")
        with pytest.raises(ValidationError):
            load_settings()

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, CryptoProfile.DEFAULT),
            ("cnsa2", CryptoProfile.CNSA2),
            ("cnsa2-strict", CryptoProfile.CNSA2_STRICT),
            ("public-web", CryptoProfile.PUBLIC_WEB),
        ],
    )
    def test_crypto_profile_comes_from_the_environment(self, monkeypatch, value, expected):
        monkeypatch.delenv("DFE_ENGINE_CRYPTO_PROFILE", raising=False)
        if value is not None:
            monkeypatch.setenv("DFE_ENGINE_CRYPTO_PROFILE", value)
        assert load_settings().crypto_profile is expected

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("standard", "retired"),
            ("prod", "retired"),
            ("highsec", "retired"),
            ("weak", "unknown TLS profile"),
            ("PROD", "unknown TLS profile"),
            ("high-sec", "unknown TLS profile"),
            ("fips", "FIPS 140-3"),
        ],
    )
    def test_crypto_profile_refuses_a_retired_or_unknown_name(self, monkeypatch, value, message):
        monkeypatch.setenv("DFE_ENGINE_CRYPTO_PROFILE", value)
        with pytest.raises(ValidationError, match=message):
            load_settings()

    def test_a_connection_takes_the_exception_the_environment_names(self, monkeypatch):
        monkeypatch.setenv(
            "DFE_ENGINE_TLS_EXCEPTIONS",
            '{"oidc": {"name": "corp-idp", "reason": "RSA-2048 chain", '
            '"signatures": ["public_pki"], "groups": "x25519"}}',
        )
        settings = load_settings()

        posture = settings.outbound_tls("oidc")
        assert posture.profile is CryptoProfile.DEFAULT
        named = posture.exception
        assert named is not None
        assert (named.name, named.signatures, named.groups) == (
            "corp-idp",
            ("public_pki",),
            ("x25519",),
        )
        assert settings.outbound_tls("forge").exception is None

    def test_the_kafka_connection_takes_an_exception_the_environment_names(self, monkeypatch):
        monkeypatch.setenv(
            "DFE_ENGINE_TLS_EXCEPTIONS",
            '{"kafka": {"name": "msk", "reason": "RSA chain", "signatures": "public_pki"}}',
        )
        named = load_settings().outbound_tls("kafka").exception

        assert named is not None
        assert (named.name, named.signatures) == ("msk", ("public_pki",))

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ('{"oidc": ', "not valid JSON"),
            ('{"nowhere": {"name": "a", "reason": "b", "groups": "x25519"}}', "tls_exceptions"),
            ('{"oidc": {"name": "a", "reason": "b", "groups": "x25519", "colour": 1}}', "colour"),
            ('{"oidc": {"name": "a", "reason": "b"}}', "widens nothing"),
            ('{"oidc": {"name": "a", "reason": " ", "groups": "x25519"}}', "reason"),
            ('{"oidc": {"name": "none", "reason": "b", "groups": "x25519"}}', "reserved"),
            ('{"oidc": {"name": "a", "reason": "b", "groups": "secp384r1"}}', "already in profile"),
            ('{"oidc": {"name": "a", "reason": "b", "groups": "no-such-group"}}', "not one this"),
        ],
    )
    def test_a_tls_exception_scalo_would_refuse_fails_the_load(self, monkeypatch, value, message):
        monkeypatch.setenv("DFE_ENGINE_TLS_EXCEPTIONS", value)
        with pytest.raises(ValueError, match=message):
            load_settings()

    def test_cnsa2_strict_takes_no_exception(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CRYPTO_PROFILE", "cnsa2-strict")
        monkeypatch.setenv(
            "DFE_ENGINE_TLS_EXCEPTIONS",
            '{"forge": {"name": "a", "reason": "b", "groups": "x25519"}}',
        )
        with pytest.raises(ValueError, match="takes no exception"):
            load_settings()

    @pytest.mark.parametrize(
        ("provider", "accepted"), [("openbao", True), ("vault", True), ("file", False)]
    )
    def test_the_secrets_exception_belongs_to_a_backend_with_a_server(
        self, monkeypatch, provider, accepted
    ):
        monkeypatch.setenv("DFE_ENGINE_SECRETS_PROVIDER", provider)
        monkeypatch.setenv(
            "DFE_ENGINE_SECRETS_TLS_EXCEPTION",
            '{"name": "bao", "reason": "RSA-2048 chain", "signatures": "public_pki"}',
        )
        if not accepted:
            with pytest.raises(ValueError, match="DFE_ENGINE_SECRETS_TLS_EXCEPTION"):
                load_settings()
            return
        configured = load_settings().secrets.tls_exception
        assert configured is not None
        assert configured.name == "bao"

    def test_clickhouse_platform_ships_auto(self, monkeypatch):
        monkeypatch.delenv("DFE_ENGINE_CLICKHOUSE_PLATFORM", raising=False)
        assert load_settings().clickhouse.platform == "auto"

    @pytest.mark.parametrize(
        ("value", "stored"), [("cloud", "cloud"), (" Self_Hosted ", "self_hosted")]
    )
    def test_clickhouse_platform_override_is_read_from_the_environment(
        self, monkeypatch, value, stored
    ):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_PLATFORM", value)
        assert load_settings().clickhouse.platform == stored

    def test_clickhouse_platform_refuses_an_unknown_choice_naming_the_list(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_PLATFORM", "hybrid")
        with pytest.raises(ValidationError, match="auto, cloud, self_hosted"):
            load_settings()

    def test_api_cors_origins_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_API_CORS_ORIGINS", "http://a.com,http://b.com")
        settings = load_settings()
        assert settings.api.cors_origins == ["http://a.com", "http://b.com"]

    def test_api_key_default_ttl_is_ninety_days(self):
        assert load_settings().auth.api_key_default_ttl_days == 90

    def test_api_key_default_ttl_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_API_KEY_DEFAULT_TTL_DAYS", "0")
        assert load_settings().auth.api_key_default_ttl_days == 0

    def test_api_cors_origins_trust_no_localhost_outside_a_dev_posture(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_ENV", "production")
        monkeypatch.setenv(
            "DFE_ENGINE_API_JWT_SECRET", "a-production-secret-at-least-32-bytes-long"
        )
        assert load_settings().api.cors_origins == []

    def test_api_cors_origins_trust_the_local_console_in_a_dev_posture(self):
        assert load_settings().api.cors_origins == [
            "http://localhost:5173",
            "http://localhost:5174",
            "http://localhost:3000",
        ]

    def test_api_cors_origins_set_in_production_are_taken_as_set(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_ENV", "production")
        monkeypatch.setenv(
            "DFE_ENGINE_API_JWT_SECRET", "a-production-secret-at-least-32-bytes-long"
        )
        monkeypatch.setenv("DFE_ENGINE_API_CORS_ORIGINS", "https://console.example")
        assert load_settings().api.cors_origins == ["https://console.example"]

    def test_api_forwarded_allow_ips_defaults_to_loopback(self):
        assert APISettings().forwarded_allow_ips == "127.0.0.1"

    def test_api_max_session_minutes_defaults_to_twelve_hours(self):
        assert load_settings().api.max_session_minutes == 720

    def test_api_max_session_minutes_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_API_MAX_SESSION_MINUTES", "90")
        assert load_settings().api.max_session_minutes == 90

    def test_api_thread_switch_seconds_override(self, monkeypatch):
        assert load_settings().api.thread_switch_seconds == 0.0001
        monkeypatch.setenv("DFE_ENGINE_API_THREAD_SWITCH_SECONDS", "0.001")
        assert load_settings().api.thread_switch_seconds == 0.001
        monkeypatch.setenv("DFE_ENGINE_API_THREAD_SWITCH_SECONDS", "0.0000001")
        with pytest.raises(ValueError, match="thread_switch_seconds"):
            load_settings()

    def test_login_throttle_defaults(self):
        throttle = load_settings().auth.login_throttle
        assert throttle.enabled is True
        assert (throttle.username_failures, throttle.client_failures) == (5, 20)
        assert throttle.max_delay_seconds == 900

    def test_login_throttle_overrides(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOGIN_THROTTLE_ENABLED", "false")
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOGIN_THROTTLE_USERNAME_FAILURES", "3")
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOGIN_THROTTLE_CLIENT_FAILURES", "40")
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOGIN_THROTTLE_MAX_DELAY_SECONDS", "120")
        throttle = load_settings().auth.login_throttle
        assert throttle.enabled is False
        assert (throttle.username_failures, throttle.client_failures) == (3, 40)
        assert throttle.max_delay_seconds == 120

    def test_oidc_group_sync_defaults(self):
        auth = load_settings().auth
        assert auth.oidc_group_sync_enabled is True
        assert auth.oidc_group_sync_tick_seconds == 60

    def test_oidc_group_sync_overrides(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_OIDC_GROUP_SYNC_ENABLED", "false")
        monkeypatch.setenv("DFE_ENGINE_AUTH_OIDC_GROUP_SYNC_TICK_SECONDS", "15")
        auth = load_settings().auth
        assert auth.oidc_group_sync_enabled is False
        assert auth.oidc_group_sync_tick_seconds == 15

    def test_oidc_group_sync_tick_below_one_second_is_refused(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_OIDC_GROUP_SYNC_TICK_SECONDS", "0")
        with pytest.raises(ValidationError):
            load_settings()

    def test_oidc_login_directory_deadline_defaults_to_ten_seconds(self):
        assert load_settings().auth.oidc_login_directory_deadline_seconds == 10.0

    def test_oidc_login_directory_deadline_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_OIDC_LOGIN_DIRECTORY_DEADLINE_SECONDS", "2.5")
        assert load_settings().auth.oidc_login_directory_deadline_seconds == 2.5

    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_oidc_login_directory_deadline_must_be_positive(self, monkeypatch, value):
        monkeypatch.setenv("DFE_ENGINE_AUTH_OIDC_LOGIN_DIRECTORY_DEADLINE_SECONDS", value)
        with pytest.raises(ValidationError):
            load_settings()

    def test_a_config_file_still_carrying_auth_oidc_loads(self, tmp_path):
        # Older deployed files carry an auth.oidc block no field reads. They must still load.
        target = tmp_path / "dfe.yaml"
        target.write_text(
            yaml_dump_string({"auth": {"oidc": {"providers_dir": "/x", "sync_enabled": False}}}),
            encoding="utf-8",
        )
        assert load_settings(str(target)).auth.oidc_group_sync_enabled is True

    def test_api_max_request_body_bytes_defaults_to_four_mib(self):
        assert load_settings().api.max_request_body_bytes == 4 * 1024 * 1024

    def test_api_max_request_body_bytes_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_API_MAX_REQUEST_BODY_BYTES", "65536")
        assert load_settings().api.max_request_body_bytes == 65_536

    @pytest.mark.parametrize(("value", "expected"), [("true", True), ("false", False)])
    def test_api_docs_enabled_override(self, monkeypatch, value, expected):
        monkeypatch.setenv("DFE_ENGINE_API_DOCS_ENABLED", value)
        assert load_settings().api.docs_enabled is expected

    @pytest.mark.parametrize(("value", "expected"), [("true", True), ("false", False)])
    def test_mcp_enabled_override(self, monkeypatch, value, expected):
        monkeypatch.setenv("DFE_ENGINE_MCP_ENABLED", value)
        assert load_settings().mcp.enabled is expected

    def test_api_docs_enabled_is_unset_by_default(self):
        assert load_settings().api.docs_enabled is None

    def test_auth_enabled_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_ENABLED", "true")
        monkeypatch.setenv("DFE_ENGINE_ENV", "dev")  # dev posture: placeholder secret allowed
        settings = load_settings()
        assert settings.auth.enabled is True

    def test_placeholder_jwt_secret_rejected_in_production(self, monkeypatch):
        # Security guard: auth on + production posture + the known dev secret must
        # fail fast rather than run with a forgeable token key. The posture is set
        # explicitly -- _hermetic_env declares a dev one, which would make this
        # pass or fail for the wrong reason.
        monkeypatch.setenv("DFE_ENGINE_ENV", "production")
        monkeypatch.setenv("DFE_ENGINE_AUTH_ENABLED", "true")
        with pytest.raises(ValidationError):
            load_settings()

    @pytest.mark.parametrize(
        ("name", "value", "field"),
        [
            ("DFE_ENGINE_API_JWT_SECRET", "hunter2-7f3a", "api.jwt_secret"),
            (
                "DFE_ENGINE_AUTH_LOCAL_SEED_ACCOUNTS",
                '[{"password": "hunter2-7f3a"}]',
                "auth.local.seed_accounts.0.username",
            ),
        ],
        ids=["section", "nested"],
    )
    def test_a_refused_setting_is_named_without_its_value(self, monkeypatch, name, value, field):
        monkeypatch.setenv(name, value)

        with pytest.raises(ValidationError) as refused:
            load_settings()

        assert field in str(refused.value).splitlines()
        assert "hunter2" not in f"{refused.value} {refused.value!r}"

    def test_placeholder_jwt_secret_allowed_in_dev(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_ENABLED", "true")
        monkeypatch.setenv("DFE_ENGINE_ENV", "dev")
        assert load_settings().auth.enabled is True

    def test_production_accepts_real_jwt_secret(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_ENV", "production")
        monkeypatch.setenv("DFE_ENGINE_AUTH_ENABLED", "true")
        monkeypatch.setenv("DFE_ENGINE_API_JWT_SECRET", "a-real-production-secret-over-32-bytes")
        assert load_settings().auth.enabled is True

    def test_auth_dir_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DFE_ENGINE_AUTH_DIR", str(tmp_path / "auth"))
        settings = load_settings()
        assert settings.auth.auth_dir == str(tmp_path / "auth")

    def test_local_admin_name_and_password_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME", "breakglass")
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD", "a-configured-admin-password")
        settings = load_settings()
        assert settings.auth.local.admin_name == "breakglass"
        assert settings.auth.local.admin_password == "a-configured-admin-password"

    def test_local_admin_unset_falls_back_to_shipped_defaults(self, monkeypatch):
        # Unset leaves the defaults.yaml values, so a deploy that sets neither
        # var seeds the admin account with the published "changeme".
        monkeypatch.delenv("DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME", raising=False)
        monkeypatch.delenv("DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD", raising=False)
        settings = load_settings()
        assert settings.auth.local.admin_name == "admin"
        assert settings.auth.local.admin_password == "changeme"

    def test_seed_accounts_json_override(self, monkeypatch):
        monkeypatch.setenv(
            "DFE_ENGINE_AUTH_LOCAL_SEED_ACCOUNTS",
            '[{"username": "kay", "password": "pw-long", "groups": ["dfe-analysts"]}]',
        )
        settings = load_settings()
        assert len(settings.auth.local.seed_accounts) == 1
        seed = settings.auth.local.seed_accounts[0]
        assert seed.username == "kay"
        assert seed.password == "pw-long"
        assert seed.groups == ["dfe-analysts"]

    def test_seed_accounts_malformed_json_fails_loud(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_LOCAL_SEED_ACCOUNTS", "{not-json")
        with pytest.raises(ValueError, match="not valid JSON"):
            load_settings()

    def test_proxy_provider_defaults_to_the_protocol_name(self):
        # Changing this default would refuse every account a proxy-only deployment
        # has already stamped.
        assert load_settings().auth.proxy_provider == "oidc"

    def test_proxy_provider_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_PROXY_PROVIDER", "entra")
        assert load_settings().auth.proxy_provider == "entra"

    def test_source_provider_bindings_default_empty(self):
        # Fail closed: nothing is adoptable until a deployment says so.
        assert load_settings().auth.source_provider_bindings == {}

    def test_source_provider_bindings_json_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_SOURCE_PROVIDER_BINDINGS", '{"scim": "entra"}')
        assert load_settings().auth.source_provider_bindings == {"scim": "entra"}

    def test_source_provider_bindings_malformed_json_fails_loud(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_AUTH_SOURCE_PROVIDER_BINDINGS", "{not-json")
        with pytest.raises(ValueError, match="not valid JSON"):
            load_settings()

    def test_seed_orgs_json_override(self, monkeypatch):
        monkeypatch.setenv(
            "DFE_ENGINE_ORGS_SEED_ORGS",
            '[{"name": "acme", "display_name": "Acme Corp", "org_ids": ["acme"]}]',
        )
        settings = load_settings()
        assert len(settings.orgs.seed_orgs) == 1
        seed = settings.orgs.seed_orgs[0]
        assert seed.name == "acme"
        assert seed.display_name == "Acme Corp"
        assert seed.org_ids == ["acme"]

    def test_seed_orgs_default_empty(self):
        assert load_settings().orgs.seed_orgs == []

    def test_stack_app_versions_default_empty(self):
        # Empty is Docker, where each app checks for itself.
        assert load_settings().stack_app_versions == {}

    @pytest.mark.parametrize(
        ("raw", "refusal"),
        [
            ("{not-json", "not valid JSON"),
            ('{"dfe-loader": 1}', "stack_app_versions"),
            ('["dfe-loader"]', "stack_app_versions"),
        ],
    )
    def test_stack_app_versions_that_are_not_a_map_of_strings_fail_loud(
        self, monkeypatch, raw, refusal
    ):
        monkeypatch.setenv("DFE_ENGINE_STACK_APP_VERSIONS", raw)
        with pytest.raises(ValueError, match=refusal):
            load_settings()

    def test_seed_orgs_malformed_json_fails_loud(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_ORGS_SEED_ORGS", "{not-json")
        with pytest.raises(ValueError, match="not valid JSON"):
            load_settings()

    def test_seed_orgs_invalid_name_fails_at_startup(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_ORGS_SEED_ORGS", '[{"name": "../escape"}]')
        with pytest.raises(ValueError, match="name"):
            load_settings()

    @pytest.mark.parametrize("name", ["CLICKHOUSE_HOST", "DFE_CLICKHOUSE_HOST"])
    def test_an_unprefixed_or_old_name_is_not_read(self, monkeypatch, name):
        default = load_settings().clickhouse.host
        monkeypatch.setenv(name, "other.ch.com")
        assert load_settings().clickhouse.host == default

    @pytest.mark.parametrize(
        ("name", "value", "replacement"),
        [
            ("DFE_ENGINE_CLICKHOUSE_VERIFY", "false", "DFE_ENGINE_CLICKHOUSE_CA_CERT"),
            ("DFE_ENGINE_CLICKHOUSE_VERIFY", "true", "DFE_ENGINE_CLICKHOUSE_CA_CERT"),
            ("DFE_ENGINE_TLS_VERIFY", "false", "SSL_CERT_FILE"),
            ("DFE_ENGINE_TLS_ALLOW_WEAK", "true", "DFE_ENGINE_TLS_EXCEPTIONS"),
        ],
    )
    def test_a_removed_tls_variable_fails_the_load_naming_its_replacement(
        self, monkeypatch, name, value, replacement
    ):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError, match=name) as raised:
            load_settings()
        assert replacement in str(raised.value)

    @pytest.mark.parametrize("value", [False, True, None])
    def test_a_config_file_setting_clickhouse_verify_fails_the_load(self, tmp_path, value):
        target = _config_file(tmp_path, "clickhouse.verify", value)
        with pytest.raises(ValidationError, match="DFE_ENGINE_CLICKHOUSE_CA_CERT"):
            load_settings(target)

    def test_a_removed_variable_set_empty_reads_as_unset(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_VERIFY", "")
        assert load_settings().clickhouse.secure is True

    @pytest.mark.parametrize(
        ("posture", "operator", "app_env", "production"),
        [
            ("production", {}, "production", True),
            (None, {}, "production", True),
            ("staging", {}, "production", True),
            ("dev", {}, "dev", False),
            ("CI", {}, "ci", False),
            ("production", {"APP_ENV": "  "}, "production", True),
            ("production", {"APP_ENV": "development"}, "development", False),
            ("dev", {"APP_ENV": "production"}, "production", True),
            ("dev", {"ENVIRONMENT": "prod"}, None, True),
            ("production", {"ENV": "local"}, None, False),
        ],
    )
    def test_the_posture_reaches_scalo_as_app_env_unless_the_operator_named_one(
        self, monkeypatch, posture, operator, app_env, production
    ):
        from scalo.config.config import is_production

        # setenv records each variable's value first, so teardown puts back what was there.
        for name in ("APP_ENV", "ENVIRONMENT", "ENV"):
            monkeypatch.setenv(name, "")
            monkeypatch.delenv(name)
        for name, value in operator.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("DFE_ENGINE_ENV", raising=False)
        if posture is not None:
            monkeypatch.setenv("DFE_ENGINE_ENV", posture)
        monkeypatch.setenv(
            "DFE_ENGINE_API_JWT_SECRET", "a-production-secret-at-least-32-bytes-long"
        )

        load_settings()

        assert os.environ.get("APP_ENV") == app_env
        assert is_production() is production

    def test_clickhouse_ca_cert_override_flows_to_config(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_CA_CERT", "/etc/ssl/internal-ca.pem")
        settings = load_settings()
        assert settings.clickhouse.ca_cert == "/etc/ssl/internal-ca.pem"
        from dfe_engine.settings import get_clickhouse_config

        assert get_clickhouse_config(settings)["ch_ca_cert"] == "/etc/ssl/internal-ca.pem"

    def test_alert_channels_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_HUNTS_ALERT_CHANNELS", "email,slack")
        settings = load_settings()
        assert "email" in settings.hunts.alert_channels

    def test_profile_defaults_to_unknown(self):
        # An engine nobody told cannot judge which apps a tier offers, and says so
        # rather than guessing the widest deployment.
        assert load_settings().deployment.profile == ""

    def test_admin_links_override_is_held_as_given(self, monkeypatch):
        # Parsing is left to dfe_engine.admin_links, so a broken list cannot fail the load.
        monkeypatch.setenv("DFE_ENGINE_ADMIN_LINKS", ' [{"name": "Argo CD",  ')
        settings = load_settings()
        assert settings.deployment.admin_links == '[{"name": "Argo CD",'

    def test_admin_links_default_to_none_listed(self):
        assert load_settings().deployment.admin_links == []

    def test_hunt_detection_cap_defaults(self):
        hunts = load_settings().hunts
        assert hunts.max_detections_per_run == 1000
        assert hunts.max_detections_per_run_ceiling == 10_000

    def test_hunt_detection_cap_override(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_HUNTS_MAX_DETECTIONS_PER_RUN", "50")
        monkeypatch.setenv("DFE_ENGINE_HUNTS_MAX_DETECTIONS_PER_RUN_CEILING", "500")
        hunts = load_settings().hunts
        assert hunts.max_detections_per_run == 50
        assert hunts.max_detections_per_run_ceiling == 500

    @pytest.mark.parametrize("field", ["max_detections_per_run", "max_detections_per_run_ceiling"])
    @pytest.mark.parametrize("value", [0, -1])
    def test_hunt_detection_cap_refuses_unbounded(self, field, value):
        # 0 would read as "no cap" to anyone used to 0 = unlimited. It is refused instead.
        from dfe_engine.settings import HuntsSettings

        with pytest.raises(ValidationError):
            HuntsSettings(**{field: value})

    @pytest.mark.parametrize(
        ("path", "env", "default", "raw", "expected"),
        [
            ("hunts.phase_spread_fraction", "HUNTS_PHASE_SPREAD_FRACTION", 0.8, "0.5", 0.5),
            ("hunts.max_memory_usage", "HUNTS_MAX_MEMORY_USAGE", 6656 * 1024**2, "0", 0),
            ("hunts.autodisable.enabled", "HUNTS_AUTODISABLE_ENABLED", True, "false", False),
            ("hunts.autodisable.failures", "HUNTS_AUTODISABLE_FAILURES", 3, "5", 5),
            (
                "hunts.autodisable.window_seconds",
                "HUNTS_AUTODISABLE_WINDOW_SECONDS",
                3600,
                "900",
                900,
            ),
            ("hunts.smoothing.cycle_seconds", "HUNTS_SMOOTHING_CYCLE_SECONDS", 300.0, "60", 60.0),
            ("hunts.smoothing.bucket_seconds", "HUNTS_SMOOTHING_BUCKET_SECONDS", 30, "10", 10),
            ("hunts.smoothing.window_days", "HUNTS_SMOOTHING_WINDOW_DAYS", 7, "3", 3),
            ("hunts.smoothing.cost_quantile", "HUNTS_SMOOTHING_COST_QUANTILE", 0.95, "0.9", 0.9),
            (
                "hunts.smoothing.max_step_fraction",
                "HUNTS_SMOOTHING_MAX_STEP_FRACTION",
                0.1,
                "0.25",
                0.25,
            ),
            ("hunts.smoothing.hysteresis", "HUNTS_SMOOTHING_HYSTERESIS", 0.01, "0.05", 0.05),
            ("hunts.smoothing.cooldown_cycles", "HUNTS_SMOOTHING_COOLDOWN_CYCLES", 2, "0", 0),
            ("hunts.smoothing.weight_memory", "HUNTS_SMOOTHING_WEIGHT_MEMORY", 0.5, "0.75", 0.75),
            (
                "hunts.smoothing.memory_cap_bytes",
                "HUNTS_SMOOTHING_MEMORY_CAP_BYTES",
                0,
                "1073741824",
                1073741824,
            ),
            (
                "hunts.smoothing.horizon_max_seconds",
                "HUNTS_SMOOTHING_HORIZON_MAX_SECONDS",
                86400,
                "3600",
                3600,
            ),
            (
                "hunts.failure_backoff_initial_seconds",
                "HUNTS_FAILURE_BACKOFF_INITIAL_SECONDS",
                30.0,
                "5",
                5.0,
            ),
            (
                "hunts.failure_backoff_max_seconds",
                "HUNTS_FAILURE_BACKOFF_MAX_SECONDS",
                600.0,
                "900",
                900.0,
            ),
            (
                "hunts.failure_reminder_seconds",
                "HUNTS_FAILURE_REMINDER_SECONDS",
                3600.0,
                "60",
                60.0,
            ),
            (
                "hunts.alert_retry_seconds",
                "HUNTS_ALERT_RETRY_SECONDS",
                86400,
                "3600",
                3600,
            ),
            ("hunts.alert_retry_seconds", "HUNTS_ALERT_RETRY_SECONDS", 86400, "0", 0),
            ("hunts.measure_fire_cost", "HUNTS_MEASURE_FIRE_COST", False, "true", True),
            (
                "transform_validation.dry_run_max_events",
                "TRANSFORM_DRY_RUN_MAX_EVENTS",
                100,
                "25",
                25,
            ),
            (
                "transform_validation.dry_run_max_output_bytes",
                "TRANSFORM_DRY_RUN_MAX_OUTPUT_BYTES",
                262_144,
                "1024",
                1024,
            ),
            (
                "transform_validation.dry_run_timeout_seconds",
                "TRANSFORM_DRY_RUN_TIMEOUT_SECONDS",
                10.0,
                "2.5",
                2.5,
            ),
            (
                "deployment.max_replicas_ceiling",
                "DEPLOYMENT_MAX_REPLICAS_CEILING",
                1000,
                "50",
                50,
            ),
            (
                "deployment.library_max_artifact_bytes",
                "DEPLOYMENT_LIBRARY_MAX_ARTIFACT_BYTES",
                8_388_608,
                "1048576",
                1_048_576,
            ),
            (
                "query_views.direct_sql.enabled",
                "QUERY_VIEWS_DIRECT_SQL_ENABLED",
                False,
                "true",
                True,
            ),
            (
                "query_views.direct_sql.max_result_bytes",
                "QUERY_VIEWS_DIRECT_SQL_MAX_RESULT_BYTES",
                16_777_216,
                "1048576",
                1_048_576,
            ),
            ("mcp.max_answer_bytes", "MCP_MAX_ANSWER_BYTES", 1_048_576, "4096", 4096),
            ("orgs.available_ids_limit", "ORGS_AVAILABLE_IDS_LIMIT", 200, "50", 50),
            (
                "orgs.available_ids_timeout_seconds",
                "ORGS_AVAILABLE_IDS_TIMEOUT_SECONDS",
                10,
                "3",
                3,
            ),
            (
                "orgs.credential_lock_timeout_seconds",
                "ORGS_CREDENTIAL_LOCK_TIMEOUT_SECONDS",
                30,
                "5",
                5,
            ),
        ],
    )
    def test_tunables_ship_their_defaults_and_read_the_environment(
        self, monkeypatch, path, env, default, raw, expected
    ):
        def read() -> Any:
            node: Any = load_settings()
            for part in path.split("."):
                node = getattr(node, part)
            return node

        assert read() == default
        monkeypatch.setenv(f"DFE_ENGINE_{env}", raw)
        assert read() == expected

    def test_the_alert_retry_limit_refuses_what_is_not_a_whole_number(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_HUNTS_ALERT_RETRY_SECONDS", "1e3")
        with pytest.raises(ValueError, match="1e3"):
            load_settings()

    @pytest.mark.parametrize(
        "given",
        [
            {"alert_retry_seconds": -1},
            {"phase_spread_fraction": 0},
            {"phase_spread_fraction": 1.5},
            {"autodisable": {"failures": 0}},
            {"autodisable": {"window_seconds": 0}},
            {"smoothing": {"hysteresis": 1.0}},
            {"smoothing": {"max_step_fraction": 0}},
            {"smoothing": {"weight_memory": 1.5}},
            {"smoothing": {"cost_quantile": 1.5}},
            {"failure_backoff_initial_seconds": 0},
            {"failure_backoff_initial_seconds": 60, "failure_backoff_max_seconds": 30},
        ],
    )
    def test_hunt_tunables_refuse_what_cannot_schedule(self, given):
        with pytest.raises(ValidationError):
            HuntsSettings(**given)

    def test_multiple_overrides_at_once(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_HOST", "ch1.example.com")
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_PORT", "9000")
        monkeypatch.setenv("DFE_ENGINE_API_PORT", "9090")
        monkeypatch.setenv("DFE_ENGINE_AUTH_ENABLED", "true")
        monkeypatch.setenv("DFE_ENGINE_ENV", "dev")  # dev posture: placeholder secret allowed
        settings = load_settings()
        assert settings.clickhouse.host == "ch1.example.com"
        assert settings.clickhouse.port == 9000
        assert settings.api.port == 9090
        assert settings.auth.enabled is True

    @pytest.mark.parametrize(
        ("env_name", "field"),
        [
            ("DFE_ENGINE_TRANSFORM_VALIDATION_ENABLED", "enabled"),
            ("DFE_ENGINE_TRANSFORM_VALIDATION_BLOCKING", "blocking"),
            ("DFE_ENGINE_TRANSFORM_DRY_RUN_ENABLED", "dry_run"),
        ],
    )
    def test_transform_validation_override(self, monkeypatch, env_name, field):
        default = getattr(load_settings().transform_validation, field)
        monkeypatch.setenv(env_name, "false" if default else "true")
        assert getattr(load_settings().transform_validation, field) is not default


def _listed(settings: DFESettings, path: str, key: str | None) -> list:
    """The list at a dotted settings path, reduced to each item's ``key`` when given."""
    value: Any = settings.model_dump()
    for part in path.split("."):
        value = value[part]
    return value if key is None else [item[key] for item in value]


# Every list-typed setting load_settings() carries: its path, the env var that sets
# it, the env value, the item key that identifies an entry, and what that value reads as.
_LIST_SETTINGS = [
    pytest.param(
        "stack_images",
        "DFE_ENGINE_STACK_IMAGES",
        "r.example/dfe-loader:1@sha256:aa, r.example/dfe-receiver:1@sha256:bb",
        None,
        ["r.example/dfe-loader:1@sha256:aa", "r.example/dfe-receiver:1@sha256:bb"],
        id="stack_images",
    ),
    pytest.param(
        "api.cors_origins",
        "DFE_ENGINE_API_CORS_ORIGINS",
        "https://env.example",
        None,
        ["https://env.example"],
        id="api.cors_origins",
    ),
    pytest.param(
        "hunts.alert_channels",
        "DFE_ENGINE_HUNTS_ALERT_CHANNELS",
        "json://env.example",
        None,
        ["json://env.example"],
        id="hunts.alert_channels",
    ),
    pytest.param(
        "hunts.lookup_databases",
        "DFE_ENGINE_HUNTS_LOOKUP_DATABASES",
        "threat, geo",
        None,
        ["threat", "geo"],
        id="hunts.lookup_databases",
    ),
    pytest.param(
        "auth.local.seed_accounts",
        "DFE_ENGINE_AUTH_LOCAL_SEED_ACCOUNTS",
        '[{"username": "from-env"}]',
        "username",
        ["from-env"],
        id="auth.local.seed_accounts",
    ),
    pytest.param(
        "orgs.seed_orgs",
        "DFE_ENGINE_ORGS_SEED_ORGS",
        '[{"name": "from-env"}]',
        "name",
        ["from-env"],
        id="orgs.seed_orgs",
    ),
]

# The same fields as a config file sets them, plus admin_links, whose env form is a string.
_FILE_LISTS = {
    "stack_images": (["r.example/file:1@sha256:cc"], None, ["r.example/file:1@sha256:cc"]),
    "api.cors_origins": (["https://file.example"], None, ["https://file.example"]),
    "hunts.alert_channels": (["json://file.example"], None, ["json://file.example"]),
    "hunts.lookup_databases": (["intel"], None, ["intel"]),
    "auth.local.seed_accounts": ([{"username": "from-file"}], "username", ["from-file"]),
    "orgs.seed_orgs": ([{"name": "from-file"}], "name", ["from-file"]),
    "deployment.admin_links": (
        [{"name": "Argo CD", "purpose": "gitops", "url": "https://argo.example"}],
        "name",
        ["Argo CD"],
    ),
}


def _config_file(tmp_path, path: str, value: Any) -> str:
    """Write a config file that sets one dotted settings path, and return its path."""
    doc: dict = {}
    node = doc
    *parents, leaf = path.split(".")
    for part in parents:
        node = node.setdefault(part, {})
    node[leaf] = value
    target = tmp_path / "dfe.yaml"
    target.write_text(yaml_dump_string(doc), encoding="utf-8")
    return str(target)


class TestFixedContainerDeployment:
    """What a deployer with no checkout tells the engine about the containers it runs."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", {}),
            (
                "dfe-transform-elastic=demo-syslog, cisco-asa;dfe-transform-vrl=",
                {
                    "dfe-transform-elastic": frozenset({"demo-syslog", "cisco-asa"}),
                    "dfe-transform-vrl": frozenset(),
                },
            ),
        ],
    )
    def test_hosted_instances_are_read_per_app(self, raw, expected):
        assert parse_hosted_instances(raw) == expected

    @pytest.mark.parametrize(
        ("deployment", "refusal"),
        [
            ({"hosted_instances": "demo-syslog,cisco-asa"}, "is not <app>=<instance>"),
            ({"hosted_instances": "a=x;a=y"}, "name a twice"),
            ({"apply_command": "docker compose restart"}, r"must carry \{service\}"),
            # An escaped placeholder formats to a literal {service}.
            ({"apply_command": "docker compose up -d {{service}}"}, r"must carry \{service\}"),
            ({"apply_command": "up {service} {project}"}, "no other field"),
            ({"apply_command": "up {service}" * 2}, "once"),
            ({"apply_command": "up {service"}, "is not a template"),
            ({"apply_command": "up {service} }"}, "is not a template"),
            ({"apply_command": "up {service:{other}}"}, "no conversion or format spec"),
            ({"apply_command": "up {service!x}"}, "no conversion or format spec"),
            ({"apply_command": "up {service:>9}"}, "no conversion or format spec"),
        ],
    )
    def test_a_declaration_the_engine_cannot_act_on_stops_startup(self, deployment, refusal):
        with pytest.raises(ValidationError, match=refusal):
            DFESettings(env="dev", deployment=deployment)


class TestListsAcrossLayers:
    """A list is the whole value its layer sets: the layer above replaces it, never extends it."""

    @pytest.mark.parametrize("path", sorted(_FILE_LISTS))
    def test_a_config_file_list_is_taken_exactly(self, tmp_path, path):
        value, key, expected = _FILE_LISTS[path]
        settings = load_settings(_config_file(tmp_path, path, value))
        assert _listed(settings, path, key) == expected

    @pytest.mark.parametrize(("path", "env_name", "env_value", "key", "expected"), _LIST_SETTINGS)
    def test_an_env_list_replaces_the_config_file_list(
        self, monkeypatch, tmp_path, path, env_name, env_value, key, expected
    ):
        file_value = _FILE_LISTS[path][0]
        monkeypatch.setenv(env_name, env_value)
        settings = load_settings(_config_file(tmp_path, path, file_value))
        assert _listed(settings, path, key) == expected

    def test_an_env_list_replaces_the_shipped_default(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_API_CORS_ORIGINS", "https://a.example,https://b.example")
        assert load_settings().api.cors_origins == ["https://a.example", "https://b.example"]


def test_the_hunt_timestamp_field_is_one_column_name():
    assert HuntsSettings(checkpoint_timestamp_field="_timestamp").checkpoint_timestamp_field

    with pytest.raises(ValidationError, match="is not a column name"):
        HuntsSettings(checkpoint_timestamp_field="lower(host)")


class TestLookupDatabases:
    """The shared reference databases a rule may look values up in: none unless listed."""

    def test_no_database_is_listed_by_default(self):
        assert load_settings().hunts.lookup_databases == []

    def test_a_repeated_name_is_listed_once(self):
        assert HuntsSettings(lookup_databases=["threat", "geo", "threat"]).lookup_databases == [
            "threat",
            "geo",
        ]

    @pytest.mark.parametrize(
        "name", ["", "threat intel", "threat.iocs", "`threat`", "1threat", "thr'eat"]
    )
    def test_a_name_that_is_not_a_plain_database_name_is_refused(self, name):
        with pytest.raises(ValidationError, match="lookup database"):
            HuntsSettings(lookup_databases=[name])

    @pytest.mark.parametrize(
        "name", ["system", "SYSTEM", "information_schema", "INFORMATION_SCHEMA"]
    )
    def test_a_clickhouse_catalogue_is_refused(self, name):
        """ClickHouse's own databases describe every org's tables and queries."""
        with pytest.raises(ValidationError, match="ClickHouse's own"):
            HuntsSettings(lookup_databases=[name])

    def test_the_data_database_is_refused(self, monkeypatch):
        """Every org's rows are in it, so a lookup there reads them all."""
        monkeypatch.setenv("DFE_ENGINE_CLICKHOUSE_DATA_DATABASE", "telemetry")
        monkeypatch.setenv("DFE_ENGINE_HUNTS_LOOKUP_DATABASES", "threat,telemetry")

        with pytest.raises(ValidationError, match="telemetry"):
            load_settings()


class TestHuntDir:
    """One directory, which the engine's hunt registry and the hunt runner both read as is."""

    def test_surrounding_space_is_dropped(self):
        assert HuntsSettings(hunt_dir="  /config/hunts \n").hunt_dir == "/config/hunts"

    def test_a_list_of_directories_is_refused(self, monkeypatch):
        """The engine read only the first and the runner none, so a list ran no hunt."""
        monkeypatch.setenv("DFE_ENGINE_HUNTS_DIR", "/config/hunts,/extra/hunts")

        with pytest.raises(ValidationError, match="one directory"):
            load_settings()

    def test_the_engine_writes_where_the_runner_reads(self, tmp_path):
        from dfe_engine.api.deps import (
            bootstrap_registries,
            get_hunt_config_registry_optional,
            shutdown_registries,
        )
        from dfe_engine.hunts.spec_loader import load_specs

        settings = DFESettings(env="test", hunts=HuntsSettings(hunt_dir=f" {tmp_path / 'hunts'} "))
        bootstrap_registries(settings)
        try:
            get_hunt_config_registry_optional().save("windows_hunt", {"cron": "*/5 * * * *"})
        finally:
            shutdown_registries()

        assert set(load_specs(settings.hunts.hunt_dir)) == {"windows_hunt"}


class TestTransportAvailability:
    """What a deployment can carry a source on: the one transport it was stood up with."""

    # dfe-infra binds every stage to one transport from the profile's kafka.mode,
    # so the other one has nothing listening for a record.
    @pytest.mark.parametrize(
        ("profile", "carried"),
        [("slim", "direct"), ("mesh", "direct"), ("single", "bus"), ("scale", "bus")],
    )
    def test_a_profile_carries_the_transport_it_was_stood_up_with(
        self, profile: str, carried: SourceTransport
    ):
        from dfe_engine.settings import TransportSettings

        transport = TransportSettings(default=carried, bus_present=carried == "bus")

        assert transport.available() == {carried}, f"{profile} carries {carried} alone"

    def test_a_bus_deployment_does_not_offer_direct(self):
        from dfe_engine.settings import TransportSettings

        assert "direct" not in TransportSettings(default="bus", bus_present=True).available()

    def test_a_bus_default_without_a_bus_is_refused(self):
        from dfe_engine.settings import TransportSettings

        with pytest.raises(ValidationError, match="DFE_ENGINE_TRANSPORT_BUS_PRESENT"):
            TransportSettings(default="bus", bus_present=False)


class TestBrokerlessLocalE2e:
    """A local e2e engine with no broker is told how to run without one."""

    def test_the_e2e_example_names_settings_that_skip_the_broker(self, monkeypatch):
        """Uncommented as written, they load and leave the startup nothing to wait on a broker for."""
        import re
        from pathlib import Path

        from dfe_engine.schema.phase import _topics_skipped
        from dfe_engine.settings import DFESettings, _get_env_overrides

        example = Path(__file__).resolve().parents[2] / ".env.e2e.example"
        documented = dict(
            re.findall(
                r"^# (DFE_ENGINE_TRANSPORT_[A-Z_]+)=(\S+)", example.read_text("utf-8"), flags=re.M
            )
        )
        assert set(documented) == {
            "DFE_ENGINE_TRANSPORT_BUS_PRESENT",
            "DFE_ENGINE_TRANSPORT_DEFAULT",
        }
        for name, value in documented.items():
            monkeypatch.setenv(name, value)

        settings = DFESettings(env="test", transport=_get_env_overrides()["transport"])

        assert settings.transport.bus_present is False
        assert _topics_skipped(settings) == "this deployment carries no bus"


class TestBrokerListFromEnv:
    """An empty broker list is the operator saying there is no broker, not leaving the key unset."""

    @pytest.mark.parametrize(
        ("env", "want", "refused"),
        [
            pytest.param({}, "localhost:9092", False, id="unset_keeps_the_dev_default"),
            pytest.param(
                {"DFE_ENGINE_KAFKA_BOOTSTRAP_SERVERS": "b1:9092,b2:9092"},
                "b1:9092,b2:9092",
                False,
                id="a_list_is_read",
            ),
            pytest.param(
                {
                    "DFE_ENGINE_KAFKA_BOOTSTRAP_SERVERS": "",
                    "DFE_ENGINE_TRANSPORT_BUS_PRESENT": "false",
                },
                "",
                False,
                id="empty_without_a_bus_is_a_brokerless_deployment",
            ),
            pytest.param(
                {"DFE_ENGINE_KAFKA_BOOTSTRAP_SERVERS": ""},
                None,
                True,
                id="empty_with_a_bus_is_refused",
            ),
            pytest.param(
                {"KAFKA_BOOTSTRAP_SERVERS": "old:9092"},
                "localhost:9092",
                False,
                id="an_unprefixed_name_is_not_read",
            ),
        ],
    )
    def test_the_broker_list_follows_the_env(self, monkeypatch, env, want, refused):
        from dfe_engine.settings import _get_env_overrides

        if env.get("DFE_ENGINE_TRANSPORT_BUS_PRESENT") == "false":
            monkeypatch.setenv("DFE_ENGINE_TRANSPORT_DEFAULT", "direct")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        overrides = _get_env_overrides()
        sections = {k: overrides.get(k, {}) for k in ("kafka", "transport")}

        if refused:
            with pytest.raises(ValidationError, match="DFE_ENGINE_KAFKA_BOOTSTRAP_SERVERS"):
                DFESettings(env="test", **sections)
            return
        assert DFESettings(env="test", **sections).kafka.bootstrap_servers == want


class TestTransportMesh:
    """The deployment's half of a pool address: whether, and where."""

    def test_the_pools_are_dialled_directly_by_default(self):
        from dfe_engine.settings import TransportSettings

        transport = TransportSettings()

        assert transport.mesh_enabled is False
        assert transport.mesh_namespace == ""

    def test_mesh_without_a_namespace_is_refused(self):
        from dfe_engine.settings import TransportSettings

        with pytest.raises(ValidationError, match="DFE_ENGINE_MESH_NAMESPACE"):
            TransportSettings(mesh_enabled=True)

    def test_a_namespace_with_the_mesh_off_is_accepted(self):
        # Every profile passes the namespace. Only the switch says to use it.
        from dfe_engine.settings import TransportSettings

        assert TransportSettings(mesh_namespace="envoy-gateway-system").mesh_enabled is False

    def test_env_override(self, monkeypatch):
        from dfe_engine.settings import _get_env_overrides

        monkeypatch.setenv("DFE_ENGINE_MESH_ENABLED", "true")
        monkeypatch.setenv("DFE_ENGINE_MESH_NAMESPACE", "envoy-gateway-system")
        monkeypatch.setenv("DFE_ENGINE_DIRECT_TLS_CA", "/etc/dfe/tls/ca.crt")
        monkeypatch.setenv("DFE_ENGINE_ARCHIVER_SPOOL", "true")
        overrides = _get_env_overrides()

        assert overrides["transport"]["mesh_enabled"] is True
        assert overrides["transport"]["mesh_namespace"] == "envoy-gateway-system"
        assert overrides["transport"]["direct_tls_ca"] == "/etc/dfe/tls/ca.crt"
        assert overrides["transport"]["archiver_spool"] is True


class TestGitopsMode:
    def test_default_is_team(self):
        from dfe_engine.settings import GitopsSettings

        assert GitopsSettings().mode == "team"

    def test_solo_accepted(self):
        from dfe_engine.settings import GitopsSettings

        assert GitopsSettings(mode="solo").mode == "solo"

    def test_invalid_mode_rejected(self):
        import pytest
        from pydantic import ValidationError

        from dfe_engine.settings import GitopsSettings

        with pytest.raises(ValidationError):
            GitopsSettings(mode="duo")  # ty: ignore[invalid-argument-type]  # the refused value is the point of the test

    def test_env_override(self, monkeypatch):
        from dfe_engine.settings import _get_env_overrides

        monkeypatch.setenv("DFE_ENGINE_GITOPS_MODE", "solo")
        overrides = _get_env_overrides()
        assert overrides["gitops"]["mode"] == "solo"

    def test_write_bounds_come_from_the_environment(self, monkeypatch):
        from dfe_engine.settings import GitopsSettings, _get_env_overrides

        monkeypatch.setenv("DFE_ENGINE_GITOPS_WRITE_TIMEOUT_SECONDS", "30")
        monkeypatch.setenv("DFE_ENGINE_GITOPS_WRITE_BUDGET_SECONDS", "45.5")
        monkeypatch.setenv("DFE_ENGINE_GITOPS_WRITE_FAILURE_THRESHOLD", "5")
        monkeypatch.setenv("DFE_ENGINE_GITOPS_WRITE_RESET_TIMEOUT", "90")
        monkeypatch.setenv("DFE_ENGINE_GITOPS_WRITE_FAILURE_WINDOW_SECONDS", "600")
        write = GitopsSettings(**_get_env_overrides()["gitops"]).write
        assert write.timeout_seconds == 30.0
        assert write.budget_seconds == 45.5
        assert write.failure_threshold == 5
        assert write.reset_timeout == 90.0
        assert write.failure_window_seconds == 600.0

    def test_pack_thresholds_default_to_gits_own(self):
        from dfe_engine.settings import GitopsSettings

        pack = GitopsSettings().pack
        assert pack.loose_objects == 6700
        assert pack.packs == 50
        assert pack.interval_seconds == 300.0

    def test_pack_thresholds_come_from_the_environment(self, monkeypatch):
        from dfe_engine.settings import GitopsSettings, _get_env_overrides

        monkeypatch.setenv("DFE_ENGINE_GITOPS_PACK_LOOSE_OBJECTS", "1000")
        monkeypatch.setenv("DFE_ENGINE_GITOPS_PACK_PACKS", "0")
        monkeypatch.setenv("DFE_ENGINE_GITOPS_PACK_INTERVAL_SECONDS", "60.5")
        pack = GitopsSettings(**_get_env_overrides()["gitops"]).pack
        assert pack.loose_objects == 1000
        assert pack.packs == 0
        assert pack.interval_seconds == 60.5

    @pytest.mark.parametrize(("env", "seconds"), [(None, 60.0), ("15.5", 15.5)])
    def test_converge_interval_defaults_and_comes_from_the_environment(
        self, monkeypatch, env, seconds
    ):
        from dfe_engine.settings import GitopsSettings, _get_env_overrides

        if env is not None:
            monkeypatch.setenv("DFE_ENGINE_GITOPS_CONVERGE_INTERVAL_SECONDS", env)
        overrides = _get_env_overrides().get("gitops", {})
        assert GitopsSettings(**overrides).converge_interval_seconds == seconds

    def test_attach_retry_waits_come_from_the_environment(self, monkeypatch):
        from dfe_engine.settings import GitopsSettings, _get_env_overrides

        monkeypatch.setenv("DFE_ENGINE_GITOPS_ATTACH_RETRY_SECONDS", "2.5")
        monkeypatch.setenv("DFE_ENGINE_GITOPS_ATTACH_RETRY_MAX_SECONDS", "90")
        gitops = GitopsSettings(**_get_env_overrides()["gitops"])
        assert gitops.attach_retry_seconds == 2.5
        assert gitops.attach_retry_max_seconds == 90.0

    def test_converge_interval_refuses_zero(self):
        from dfe_engine.settings import GitopsSettings

        with pytest.raises(ValidationError):
            GitopsSettings(converge_interval_seconds=0)

    def test_write_timeout_is_longer_than_the_read_bound(self):
        from dfe_engine.settings import GitopsReadSettings, GitopsWriteSettings

        timeout = GitopsWriteSettings.model_fields["timeout_seconds"].default
        assert timeout > GitopsReadSettings.model_fields["timeout_seconds"].default

    def test_the_read_bound_defaults_to_three_seconds(self):
        from dfe_engine.settings import GitopsSettings

        assert GitopsSettings().read.timeout_seconds == 3.0

    def test_the_read_bound_comes_from_the_environment(self, monkeypatch):
        from dfe_engine.settings import GitopsSettings, _get_env_overrides

        monkeypatch.setenv("DFE_ENGINE_GITOPS_READ_TIMEOUT_SECONDS", "1.5")
        read = GitopsSettings(**_get_env_overrides()["gitops"]).read
        assert read.timeout_seconds == 1.5


class TestIsDevPosture:
    def test_dev_postures(self):
        from dfe_engine.settings import is_dev_posture

        for env in ("dev", "development", "local", "test", "ci", " DEV "):
            assert is_dev_posture(env) is True

    def test_production_postures(self):
        from dfe_engine.settings import is_dev_posture

        for env in ("production", "prod", "staging", ""):
            assert is_dev_posture(env) is False


class TestProductionPostureCannotShipWithAuthOff:
    """The production posture must not be satisfiable with authorization off.

    ``DFESettings.env`` defaults to ``"production"`` and its own description calls
    that "default, secure". ``AuthSettings.enabled`` defaults to ``False``. Under
    that pair:

    * ``get_current_user`` path 4 (api/deps.py) returns
      ``AuthContext(user_id="dev", roles=["admin"])`` for a request carrying no
      credentials at all;
    * ``authorize(..., enabled=False)`` short-circuits to
      ``allowed=True, reason="auth_disabled"``, so every ``require_action`` and
      ``check_action`` on every REST handler passes.

    The weak-jwt-secret guard could never cover this: it is itself gated on
    ``self.auth.enabled``. Nothing logged and nothing raised, so the deployment
    looked configured and enforced nothing.

    Closed in two places. ``DFESettings`` refuses to load the pairing, and
    ``api/deps.py`` path 4 gates its root context on ``is_dev_posture(env)`` as
    well as the flag, for anything holding a settings object that did not come
    through the validator.

    The shipped Helm chart sets ``config.auth.enabled: true``, so a chart install
    was always covered. A plain container was not.
    """

    def test_production_posture_with_auth_off_refuses_to_load(self):
        with pytest.raises(ValidationError, match="grants every unauthenticated caller"):
            DFESettings(env="production", auth=AuthSettings(enabled=False))

    def test_production_posture_rejects_e2e_server(self):
        with pytest.raises(ValidationError, match="e2e_server"):
            DFESettings(env="production", e2e_server=True)

    def test_dev_posture_allows_e2e_server(self):
        settings = DFESettings(env="test", e2e_server=True)
        assert settings.e2e_server is True

    def test_dev_posture_with_auth_off_still_loads(self):
        # The opt-out has to keep working, or every local dev setup breaks.
        for env in ("dev", "development", "local", "test", "ci"):
            settings = DFESettings(env=env, auth=AuthSettings(enabled=False))
            assert settings.auth.enabled is False

    def test_shipped_defaults_enable_auth(self, monkeypatch):
        """defaults.yaml is the file a plain container runs on."""
        monkeypatch.setenv("DFE_ENGINE_ENV", "production")
        monkeypatch.setenv("DFE_ENGINE_API_JWT_SECRET", "a-real-production-secret-over-32-bytes")
        assert load_settings().auth.enabled is True

    def test_deps_root_context_condition_excludes_a_production_posture(self):
        """The second line, for a settings object that skipped the validator.

        ``api/deps.py`` path 4 returns ``AuthContext(user_id="dev",
        roles=["admin"])`` when ``not auth.enabled and is_dev_posture(env)``. The
        flag alone was the whole condition, so a production posture reached it.
        ``model_construct`` is how a settings object gets here without the
        validator above having run.
        """
        from dfe_engine.settings import is_dev_posture

        prod = DFESettings.model_construct(env="production", auth=AuthSettings(enabled=False))
        assert not (not prod.auth.enabled and is_dev_posture(prod.env))

        dev = DFESettings.model_construct(env="dev", auth=AuthSettings(enabled=False))
        assert not dev.auth.enabled
        assert is_dev_posture(dev.env)


class TestSourceProviderBindings:
    """A binding joins a stamp to ONE provider, so a chain would join names nothing declared."""

    @pytest.mark.parametrize(
        "bindings",
        [
            pytest.param({"legacy": "scim", "scim": "entra"}, id="chain"),
            pytest.param({"entra": "entra"}, id="self"),
        ],
    )
    def test_a_target_that_is_itself_a_stamp_is_refused(self, bindings):
        with pytest.raises(ValidationError, match="source_provider_bindings") as refused:
            AuthSettings(source_provider_bindings=bindings)

        assert "chain" in str(refused.value)

    def test_several_stamps_bound_to_one_provider_are_accepted(self):
        bindings = {"scim": "entra", "legacy": "entra"}

        assert AuthSettings(source_provider_bindings=bindings).source_provider_bindings == bindings


class TestWindowsListeners:
    def test_each_variable_lands_and_unset_keeps_the_default(self, monkeypatch):
        assert load_settings().ingest.wec == WecSettings()
        wanted = {
            "cert_file": "/c.pem",
            "key_file": "/k.pem",
            "kerberos_port": 6986,
            "certificate_port": 6987,
            "store": "file",
        }
        for name, value in wanted.items():
            monkeypatch.setenv(f"DFE_ENGINE_INGEST_WEC_{name.upper()}", str(value))
        reset_settings()

        assert load_settings().ingest.wec.model_dump() == wanted

    def test_one_port_for_both_methods_is_refused(self):
        with pytest.raises(ValidationError, match="the same port"):
            WecSettings(certificate_port=5986)


class TestFeatureFlags:
    """DFE_ENGINE_FEATURE_FLAGS is a JSON object of boolean flags."""

    def test_unset_means_every_flag_is_off(self):
        settings = load_settings()

        assert settings.feature_flags == {}
        assert settings.feature_enabled("rules_v2") is False

    def test_json_object_sets_each_flag(self, monkeypatch):
        monkeypatch.setenv(
            "DFE_ENGINE_FEATURE_FLAGS",
            '{"rules_v2": true, "beta_search": false}',
        )

        settings = load_settings()

        assert settings.feature_flags == {"rules_v2": True, "beta_search": False}
        assert settings.feature_enabled("rules_v2") is True
        assert settings.feature_enabled("beta_search") is False
        assert settings.feature_enabled("missing") is False

    def test_malformed_json_fails_loud(self, monkeypatch):
        monkeypatch.setenv("DFE_ENGINE_FEATURE_FLAGS", "{not-json")

        with pytest.raises(ValueError, match="not valid JSON"):
            load_settings()

    @pytest.mark.parametrize(
        "raw",
        [
            '{"rules_v2": "true"}',
            '{"rules_v2": 1}',
            '{"rules_v2": null}',
            "[]",
            "true",
        ],
    )
    def test_only_an_object_of_booleans_is_accepted(self, monkeypatch, raw):
        monkeypatch.setenv("DFE_ENGINE_FEATURE_FLAGS", raw)

        with pytest.raises(ValueError, match="feature_flags"):
            load_settings()


class TestEverySettingIsRead:
    """A field nothing reads is inert: it parses, validates, and changes nothing.

    dfe-engine is configured from a mounted file, so a missing env route is not
    the defect -- a missing READER is. The allowlist is the point: an entry
    there is a deliberate "declared ahead of its feature", which is the fact
    that goes missing otherwise.

    A reader means PYTHON code. ``defaults.yaml`` deliberately does not count:
    a default value is another declaration, and treating it as a reader hid
    seven fields, two of them bootstrap passwords.

    Known limit: any textual hit counts, so a field reached only through
    ``getattr`` or ``model_dump`` is missed. A false negative there beats
    failing the suite over dynamic access.
    """

    # Read inside settings.py, which this search skips: e2e_server by e2e_routes_enabled,
    # tls_exceptions by outbound_tls, and ciphers by TlsExceptionSettings.to_scalo.
    KNOWN_UNREAD = {
        ("DFESettings", "e2e_server"),
        ("DFESettings", "tls_exceptions"),
        # TlsExceptionSettings.to_scalo, inside settings.py, reads each axis.
        ("TlsExceptionSettings", "ciphers"),
    }

    # Names a ClickHouse SERVER setting also carries, where SQL naming the
    # server setting would otherwise read as a reader. Only an attribute
    # access counts for these.
    CH_SERVER_SETTING_NAMES = {
        "max_rows_to_read",
        "max_memory_usage",
        "max_execution_time",
    }

    def test_no_new_setting_lands_without_a_reader(self):
        import ast
        import re
        from pathlib import Path

        package = Path(__file__).resolve().parents[2] / "src" / "dfe_engine"
        settings_py = package / "settings.py"
        tree = ast.parse(settings_py.read_text(encoding="utf-8"))

        declared: list[tuple[str, str]] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            declared.extend(
                (node.name, stmt.target.id)
                for stmt in node.body
                if isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and not stmt.target.id.startswith("_")
            )

        assert declared, "parsed no settings fields -- the parser, not the code, is wrong"

        # Read the package once and search in memory. Spawning a search per
        # field also tied the check to a binary the CI image does not carry.
        corpus = "\n".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(package.rglob("*.py"))
            if path != settings_py
        )
        assert corpus, "read no package source -- the test setup, not the code, is wrong"

        def reads(field: str) -> bool:
            name = re.escape(field)
            pattern = rf"\.{name}\b" if field in self.CH_SERVER_SETTING_NAMES else rf"\b{name}\b"
            return bool(re.search(pattern, corpus))

        unread = {(cls, field) for cls, field in declared if not reads(field)}

        new = sorted(unread - self.KNOWN_UNREAD)
        assert not new, (
            f"settings fields with no reader outside settings.py: {new}. "
            "Wire it, delete it, or add it to KNOWN_UNREAD with a reason."
        )

        fixed = sorted(self.KNOWN_UNREAD - unread)
        assert not fixed, (
            f"these now have readers and must leave KNOWN_UNREAD: {fixed}. "
            "A stale allowlist hides the next one."
        )

    def test_every_env_route_names_a_real_field(self):
        """Pydantic ignores unknown keys, so a mistyped path would leave the field on its default."""
        from pydantic import BaseModel

        from dfe_engine.settings import (
            _CONFIG_DIR_SUBDIRS,
            _ENV_FIELDS,
            _ENV_JSON_FIELDS,
            DFESettings,
        )

        paths = [path for _, fields in _ENV_FIELDS for path in fields.values()]
        paths += list(_ENV_JSON_FIELDS.values()) + list(_CONFIG_DIR_SUBDIRS)
        names = [name for _, fields in _ENV_FIELDS for name in fields] + list(_ENV_JSON_FIELDS)

        assert len(names) == len(set(names)), "an env name is routed twice"
        for path in paths:
            model = DFESettings
            *parents, leaf = path.split(".")
            for part in parents:
                model = model.model_fields[part].annotation
                assert isinstance(model, type), path
                assert issubclass(model, BaseModel), path
            assert leaf in model.model_fields, path

    def test_every_feed_setting_has_a_variable(self, monkeypatch: pytest.MonkeyPatch):
        sent = {
            name: type(field.default)(field.default * 0.5)
            if isinstance(field.default, float)
            else field.default + 1
            for name, field in FeedsSettings.model_fields.items()
            if isinstance(field.default, int | float)
        } | {"hunt_cron": "0 * * * *", "allowed_hosts": ["git.example"]}
        assert sent.keys() == FeedsSettings.model_fields.keys()
        for name, value in sent.items():
            text = ",".join(value) if isinstance(value, list) else str(value)
            monkeypatch.setenv(f"DFE_ENGINE_FEEDS_{name.upper()}", text)

        assert load_settings().feeds.model_dump() == sent

    def test_no_setting_shares_a_variable_with_the_dfe_command(self) -> None:
        # `docker exec dfe-engine dfe ...` runs the command in the server's own environment.
        from dfe_engine.settings import _ENV_FIELDS, _ENV_JSON_FIELDS

        read_by_command = {
            f"DFE_ENGINE_{name}"
            for name in ("API_KEY", "API_TOKEN", "API_URL", "CONFIG_HOME", "OUTPUT", "PROFILE")
        }
        settings = {name for _, fields in _ENV_FIELDS for name in fields} | set(_ENV_JSON_FIELDS)
        assert settings.isdisjoint(read_by_command)


def test_a_credential_lock_timeout_no_lock_can_wait_is_refused() -> None:
    with pytest.raises(ValueError, match="credential_lock_timeout_seconds"):
        DFESettings(orgs={"credential_lock_timeout_seconds": 10**12})


def test_a_direct_sql_result_over_256_mib_is_refused():
    with pytest.raises(ValidationError, match="268435456"):
        DirectSqlSettings(max_result_bytes=268_435_457)
