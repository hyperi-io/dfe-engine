"""Unit tests for datasource adapters."""

from unittest.mock import MagicMock, patch

import pytest
from scalo.crypto import CryptoProfile, server_ssl_context

from dfe_engine.clickhouse import ClickHouseManager
from dfe_engine.query.datasources import (
    DatasourceAdapter,
    get_adapter,
    list_adapters,
    register_adapter,
)
from dfe_engine.query.datasources.clickhouse import (
    ClickHouseAdapter,
    RestrictedReaderUnavailableError,
    restricted_password,
)
from dfe_engine.query.models import ExplainPlan
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import DFESettings, SecretsSettings
from tests.support.tls import handshake, mint_pki


class TestAdapterRegistry:
    @pytest.mark.parametrize("scheme", ["unknown", "clickhouse"])
    def test_get_adapter_unknown(self, scheme):
        with pytest.raises(ValueError, match="Unknown datasource scheme"):
            get_adapter(f"{scheme}:target")

    def test_register_adapter_decorator(self):
        @register_adapter("test_custom")
        class CustomAdapter(DatasourceAdapter):
            def execute(self, query, params=None, timeout_seconds=30, max_rows=None):
                return [{"x": 1}], ["x"]

            def explain(self, query, params=None):
                return ExplainPlan(steps=[], warnings=[])

            def healthcheck(self):
                return True

        assert "test_custom" in list_adapters()
        adapter = get_adapter("test_custom:default")
        assert isinstance(adapter, CustomAdapter)


class TestClickHouseAdapter:
    def test_close_releases_only_what_the_adapter_opened(self):
        # spec= refuses any method ClickHouseManager does not have.
        shared = MagicMock(spec=ClickHouseManager)
        restricted = MagicMock(spec=ClickHouseManager)
        adapter = ClickHouseAdapter("default")
        adapter._manager = shared
        adapter._restricted_manager = restricted
        adapter.close()
        restricted.close.assert_called_once()
        shared.close.assert_not_called()
        assert adapter._manager is None
        assert adapter._restricted_client is None

    def test_a_configured_adapter_builds_its_own_manager(self):
        before = ClickHouseManager._instance
        first = ClickHouseAdapter("default", config={"ch_host": "ch-a.example"})
        second = ClickHouseAdapter("default", config={"ch_host": "ch-b.example"})
        assert first.manager is not second.manager
        assert first.manager.target_config_data == {"ch_host": "ch-a.example"}
        assert second.manager.target_config_data == {"ch_host": "ch-b.example"}
        assert ClickHouseManager._instance is before

    def test_close_cleans_up_the_manager_a_configured_adapter_owns(self):
        owned = MagicMock(spec=ClickHouseManager)
        adapter = ClickHouseAdapter("default", config={"ch_host": "ch-a.example"})
        adapter._manager = owned
        adapter.close()
        owned.close.assert_called_once()
        assert adapter._manager is None


class TestGetRestrictedClientTls:
    """The restricted query client takes the engine's ClickHouseSettings TLS posture."""

    def test_secure_settings_pool_on_the_profile_trusting_the_ca_cert(
        self, monkeypatch, tmp_path
    ) -> None:
        pki = mint_pki(tmp_path)
        settings = DFESettings(env="test")
        settings.query_views.restricted_password = "reader-pw"
        settings.clickhouse.secure = True
        settings.clickhouse.ca_cert = str(pki.ca_file)
        monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: settings)

        adapter = ClickHouseAdapter("default")
        with patch("clickhouse_connect.get_client") as get_client:
            adapter.get_restricted_client()
        kwargs = get_client.call_args[1]
        assert kwargs["secure"] is True
        assert kwargs["verify"] is True
        context = kwargs["pool_mgr"].connection_pool_kw["ssl_context"]
        server = server_ssl_context(
            CryptoProfile.CNSA2, cert_file=str(pki.server_cert), key_file=str(pki.server_key)
        )
        assert handshake(context, server) == "TLSv1.3"

    def test_insecure_settings_pass_no_tls_kwargs(self, monkeypatch) -> None:
        settings = DFESettings(env="test")
        settings.query_views.restricted_password = "reader-pw"
        settings.clickhouse.secure = False
        monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: settings)

        adapter = ClickHouseAdapter("default")
        with patch("clickhouse_connect.get_client") as get_client:
            adapter.get_restricted_client()
        kwargs = get_client.call_args[1]
        assert "secure" not in kwargs
        assert "verify" not in kwargs
        assert "ssl_context" not in kwargs["pool_mgr"].connection_pool_kw


class TestRestrictedReaderPassword:
    """The views run as the minted reader, on the password the reconcile gave it."""

    @pytest.fixture(autouse=True)
    def _no_provided_password(self, monkeypatch):
        monkeypatch.delenv("DFE_ENGINE_CLICKHOUSE_QUERY_READER_PASSWORD", raising=False)

    def _settings(self, tmp_path) -> DFESettings:
        return DFESettings(env="test", secrets=SecretsSettings(provider="file", path=str(tmp_path)))

    def test_the_configured_password_wins(self, tmp_path) -> None:
        settings = self._settings(tmp_path)
        build_secrets(settings.secrets).put("ch/service/query_reader", "stored-pw")
        settings.query_views.restricted_password = "configured-pw"
        assert restricted_password(settings) == "configured-pw"

    def test_unset_reads_the_minted_readers_stored_secret(self, tmp_path) -> None:
        settings = self._settings(tmp_path)
        build_secrets(settings.secrets).put("ch/service/query_reader", "stored-pw")
        assert restricted_password(settings) == "stored-pw"

    def test_the_client_connects_as_the_reader_with_the_stored_secret(self, tmp_path) -> None:
        settings = self._settings(tmp_path)
        build_secrets(settings.secrets).put("ch/service/query_reader", "stored-pw")

        with patch("clickhouse_connect.get_client") as get_client:
            ClickHouseAdapter("default").get_restricted_client(settings)
        kwargs = get_client.call_args[1]
        assert kwargs["username"] == "dfe_query_reader"
        assert kwargs["password"] == "stored-pw"

    def test_no_password_anywhere_is_refused_before_connecting(self, tmp_path) -> None:
        with patch("clickhouse_connect.get_client") as get_client:
            with pytest.raises(RestrictedReaderUnavailableError, match="dfe_query_reader"):
                ClickHouseAdapter("default").get_restricted_client(self._settings(tmp_path))
        get_client.assert_not_called()


class TestAdapterConfig:
    def test_adapter_with_config(self):
        class ConfigurableAdapter(DatasourceAdapter):
            def execute(self, query, params=None, timeout_seconds=30, max_rows=None):
                return [], []

            def explain(self, query, params=None):
                return ExplainPlan(steps=[], warnings=[])

            def healthcheck(self):
                return self.config.get("test_key") == "test_value"

        adapter = ConfigurableAdapter("default", config={"test_key": "test_value"})
        assert adapter.healthcheck() is True

    def test_adapter_default_config(self):
        class SimpleAdapter(DatasourceAdapter):
            def execute(self, query, params=None, timeout_seconds=30, max_rows=None):
                return [], []

            def explain(self, query, params=None):
                return ExplainPlan(steps=[], warnings=[])

            def healthcheck(self):
                return True

        adapter = SimpleAdapter("default")
        assert adapter.config == {}
