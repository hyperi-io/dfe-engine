#  Project:      dfe-engine
#  File:         tests/unit/test_clickhouse/test_tls.py
#  Purpose:      Tests for the shared ClickHouse TLS resolver
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for ``resolve_clickhouse_tls`` -- the single TLS builder every
clickhouse-connect client site in the engine goes through.
"""

import ssl
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver import httputil
from scalo.crypto import CryptoProfile, TlsException, server_ssl_context

from dfe_engine.clickhouse.tls import (
    ClickHouseCaCertUnreadable,
    ClickHouseTls,
    resolve_clickhouse_tls,
)
from dfe_engine.outbound_tls import OutboundTls
from tests.support.tls import handshake, mint_pki


def _resolve(
    *,
    secure: bool,
    ca_cert: str | None = None,
    host: str = "ch.internal",
    outbound: OutboundTls | None = None,
) -> ClickHouseTls:
    return resolve_clickhouse_tls(
        secure=secure, ca_cert=ca_cert, host=host, outbound=outbound or OutboundTls()
    )


def _context(**kwargs: Any) -> ssl.SSLContext:
    """The client context of a secure posture resolved with ``kwargs``."""
    context = _resolve(secure=True, **kwargs).context
    assert context is not None
    return context


def _p256_server(directory: Path) -> tuple[str, ssl.SSLContext]:
    """A server on a P-256 chain, which a ``cnsa2`` client refuses and Python's default takes."""
    pki = mint_pki(directory, p256=True)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(pki.server_cert, pki.server_key)
    return str(pki.ca_file), server


class TestSecureOff:
    def test_no_kwargs_when_insecure(self):
        tls = _resolve(secure=False)
        assert tls.connect_kwargs() == {}
        assert tls.context is None

    def test_insecure_ignores_an_unreadable_ca_cert(self, tmp_path):
        # No behaviour change when secure is off: an unreadable CA next to a
        # plain-HTTP dev setup is not an outage.
        missing = tmp_path / "does-not-exist.pem"
        tls = _resolve(secure=False, ca_cert=str(missing))
        assert tls.connect_kwargs() == {}

    def test_insecure_pool_carries_no_ssl_context(self):
        pool = _resolve(secure=False).pool_manager()
        assert "ssl_context" not in pool.connection_pool_kw


class TestSecureOn:
    def test_verify_is_always_on(self):
        kwargs = _resolve(secure=True).connect_kwargs()
        assert kwargs["secure"] is True
        assert kwargs["verify"] is True
        assert kwargs["pool_mgr"].connection_pool_kw["cert_reqs"] == "CERT_REQUIRED"

    def test_readable_ca_cert_is_carried_through(self, tmp_path):
        ca = str(mint_pki(tmp_path).ca_file)
        tls = _resolve(secure=True, ca_cert=ca)
        assert tls.ca_cert == ca

    @pytest.mark.parametrize("name", ["does-not-exist.pem", ""])
    def test_unreadable_ca_cert_refuses_naming_the_variable_and_path(self, tmp_path, name):
        missing = str(tmp_path / name) if name else ""
        with pytest.raises(
            ClickHouseCaCertUnreadable, match="DFE_ENGINE_CLICKHOUSE_CA_CERT"
        ) as raised:
            _resolve(secure=True, ca_cert=missing)
        assert f"({missing})" in str(raised.value)


class TestProfile:
    """Every client handshakes on scalo's profile, never Python's default context."""

    def test_every_pooled_connection_takes_the_profile_context(self):
        tls = _resolve(secure=True)
        pool = tls.connect_kwargs()["pool_mgr"]
        assert pool.connection_pool_kw["ssl_context"] is tls.context

    def test_cnsa2_reaches_a_p384_server_trusting_the_ca_cert(self, tmp_path):
        pki = mint_pki(tmp_path)
        server = server_ssl_context(
            CryptoProfile.CNSA2, cert_file=str(pki.server_cert), key_file=str(pki.server_key)
        )
        context = _context(ca_cert=str(pki.ca_file))
        assert handshake(context, server) == "TLSv1.3"

    def test_cnsa2_refuses_a_p256_server(self, tmp_path):
        ca, server = _p256_server(tmp_path)
        context = _context(ca_cert=ca)
        with pytest.raises(ssl.SSLError):
            handshake(context, server)

    def test_the_configured_exception_widens_the_profile(self, tmp_path):
        ca, server = _p256_server(tmp_path)
        exception = TlsException("ch-p256", "P-256 chain", signatures="public_pki")
        context = _context(ca_cert=ca, outbound=OutboundTls(exception=exception))
        assert handshake(context, server) == "TLSv1.3"

    @pytest.mark.parametrize(
        "host", ["abc123.us-west-2.aws.clickhouse.cloud", "ABC.eu-west-1.aws.ClickHouse.Cloud"]
    )
    def test_clickhouse_cloud_takes_public_rest(self, tmp_path, host):
        ca, server = _p256_server(tmp_path)
        context = _context(ca_cert=ca, host=host)
        assert handshake(context, server) == "TLSv1.3"

    @pytest.mark.parametrize("host", ["clickhouse.cloud.example.com", "notclickhouse.cloud"])
    def test_a_lookalike_host_stays_on_cnsa2(self, tmp_path, host):
        ca, server = _p256_server(tmp_path)
        context = _context(ca_cert=ca, host=host)
        with pytest.raises(ssl.SSLError):
            handshake(context, server)

    def test_cnsa2_strict_refuses_clickhouse_cloud(self):
        strict = OutboundTls(CryptoProfile.CNSA2_STRICT)
        with pytest.raises(ValueError):
            _resolve(secure=True, host="abc.us-west-2.aws.clickhouse.cloud", outbound=strict)


class TestContextReuse:
    """A reconnect loop resolves again and again, so it must not mint a context each time."""

    def test_the_same_inputs_share_one_context(self, tmp_path):
        ca = str(mint_pki(tmp_path).ca_file)
        assert _context(ca_cert=ca) is _context(ca_cert=ca)

    def test_a_reconnect_loop_registers_one_pool(self, tmp_path):
        # clickhouse-connect never frees a pool it is handed, so a pool per build leaks.
        ca = str(mint_pki(tmp_path).ca_file)
        first = _resolve(secure=True, ca_cert=ca).connect_kwargs()["pool_mgr"]
        registered = len(httputil.all_managers)
        for _ in range(5):
            again = _resolve(secure=True, ca_cert=ca).connect_kwargs()["pool_mgr"]
            assert again is first
        assert len(httputil.all_managers) == registered

    def test_a_rewritten_ca_file_gets_a_new_context(self, tmp_path):
        for name in ("first", "second"):
            (tmp_path / name).mkdir()
        first = mint_pki(tmp_path / "first")
        second = mint_pki(tmp_path / "second")
        ca = tmp_path / "ca.crt"
        ca.write_bytes(first.ca_file.read_bytes())
        before = _context(ca_cert=str(ca))
        ca.write_bytes(second.ca_file.read_bytes() + b"\n")
        server = server_ssl_context(
            CryptoProfile.CNSA2,
            cert_file=str(second.server_cert),
            key_file=str(second.server_key),
        )
        after = _context(ca_cert=str(ca))
        assert after is not before
        assert handshake(after, server) == "TLSv1.3"
