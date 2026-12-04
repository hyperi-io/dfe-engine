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

import pytest

from dfe_engine.clickhouse.tls import ClickHouseCaCertUnreadable, resolve_clickhouse_tls


class TestSecureOff:
    def test_no_kwargs_when_insecure(self):
        tls = resolve_clickhouse_tls(secure=False, ca_cert=None)
        assert tls.connect_kwargs() == {}

    def test_insecure_ignores_an_unreadable_ca_cert(self, tmp_path):
        # No behaviour change when secure is off: an unreadable CA next to a
        # plain-HTTP dev setup is not an outage.
        missing = tmp_path / "does-not-exist.pem"
        tls = resolve_clickhouse_tls(secure=False, ca_cert=str(missing))
        assert tls.connect_kwargs() == {}


class TestSecureOn:
    def test_verify_is_always_on(self):
        tls = resolve_clickhouse_tls(secure=True, ca_cert=None)
        assert tls.secure is True
        assert tls.connect_kwargs() == {"secure": True, "verify": True}

    def test_readable_ca_cert_is_carried_through(self, tmp_path):
        ca = tmp_path / "internal-ca.pem"
        ca.write_text("-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----\n")
        tls = resolve_clickhouse_tls(secure=True, ca_cert=str(ca))
        assert tls.ca_cert == str(ca)
        assert tls.connect_kwargs() == {"secure": True, "verify": True, "ca_cert": str(ca)}

    @pytest.mark.parametrize("name", ["does-not-exist.pem", ""])
    def test_unreadable_ca_cert_refuses_naming_the_variable_and_path(self, tmp_path, name):
        missing = str(tmp_path / name) if name else ""
        with pytest.raises(
            ClickHouseCaCertUnreadable, match="DFE_ENGINE_CLICKHOUSE_CA_CERT"
        ) as raised:
            resolve_clickhouse_tls(secure=True, ca_cert=missing)
        assert f"({missing})" in str(raised.value)
