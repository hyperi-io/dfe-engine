#  Project:      dfe-engine
#  File:         tests/unit/test_clickhouse/test_manager_tls.py
#  Purpose:      ClickHouseManager builds its pool + client TLS args from settings
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""``ClickHouseManager`` is the one site that pools connections itself, so its
pool manager (the TLS context and the CA in it) and its ``get_client`` kwargs must
agree -- both go through the same :func:`resolve_clickhouse_tls`, with the driver's
``get_client`` patched at the external-driver boundary rather than mocking engine code.
"""

import ssl
from unittest.mock import patch

import pytest
from clickhouse_connect.driver import httputil

from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.clickhouse.tls import ClickHouseCaCertUnreadable
from dfe_engine.settings import DFESettings, TlsExceptionSettings
from tests.support.tls import handshake, mint_pki


@pytest.fixture(autouse=True)
def _reset_manager_singleton():
    ClickHouseManager.reset_instance()
    yield
    ClickHouseManager.reset_instance()


def _pool_kw(manager: ClickHouseManager) -> tuple[dict, dict]:
    with patch("clickhouse_connect.get_client") as get_client:
        manager._live_client()
    kwargs = get_client.call_args[1]
    return kwargs, kwargs["pool_mgr"].connection_pool_kw


def test_insecure_config_passes_no_tls_kwargs():
    manager = ClickHouseManager({"ch_secure": False}, settings=DFESettings(env="test"))
    kwargs, pool_kw = _pool_kw(manager)
    assert "ssl_context" not in pool_kw
    assert "secure" not in kwargs
    assert "verify" not in kwargs


def test_secure_config_pools_on_the_profile_context(tmp_path):
    pki = mint_pki(tmp_path, p256=True)
    manager = ClickHouseManager(
        {"ch_secure": True, "ch_ca_cert": str(pki.ca_file)}, settings=DFESettings(env="test")
    )
    kwargs, pool_kw = _pool_kw(manager)
    assert kwargs["secure"] is True
    assert kwargs["verify"] is True
    assert pool_kw["cert_reqs"] == "CERT_REQUIRED"
    # cnsa2 refuses the P-256 chain that Python's default context would take.
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(pki.server_cert, pki.server_key)
    with pytest.raises(ssl.SSLError):
        handshake(pool_kw["ssl_context"], server)


def test_the_clickhouse_exception_reaches_the_pool(tmp_path):
    pki = mint_pki(tmp_path, p256=True)
    exception = TlsExceptionSettings(name="ch-p256", reason="P-256 chain", signatures="public_pki")
    settings = DFESettings(env="test", tls_exceptions={"clickhouse": exception})
    manager = ClickHouseManager(
        {"ch_secure": True, "ch_ca_cert": str(pki.ca_file)}, settings=settings
    )
    _, pool_kw = _pool_kw(manager)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(pki.server_cert, pki.server_key)
    assert handshake(pool_kw["ssl_context"], server) == "TLSv1.3"


def test_a_reconnect_releases_the_pool_it_drops():
    """clickhouse-connect keeps every pool it is handed until the client lets go of it."""
    manager = ClickHouseManager({"ch_secure": True}, settings=DFESettings(env="test"))
    _, _ = _pool_kw(manager)
    first = manager._pool_manager
    manager._reconnect()
    _, _ = _pool_kw(manager)

    assert first not in httputil.all_managers
    assert manager._pool_manager in httputil.all_managers


def test_a_failed_connect_releases_its_pool_before_the_next_attempt():
    manager = ClickHouseManager({"ch_secure": True}, settings=DFESettings(env="test"))
    with (
        patch("clickhouse_connect.get_client", side_effect=ConnectionRefusedError),
        pytest.raises(ConnectionRefusedError),
    ):
        manager._live_client()
    failed = manager._pool_manager
    _, _ = _pool_kw(manager)

    assert failed not in httputil.all_managers


def test_unreadable_ca_cert_refuses_at_connect(tmp_path):
    missing = tmp_path / "does-not-exist.pem"
    manager = ClickHouseManager({"ch_secure": True, "ch_ca_cert": str(missing)})
    with pytest.raises(ClickHouseCaCertUnreadable, match="DFE_ENGINE_CLICKHOUSE_CA_CERT"):
        manager._live_client()
