#  Project:      dfe-engine
#  File:         tests/unit/test_orgs/test_wec.py
#  Purpose:      Tests for the Windows hosts an ingest credential signs in
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for the ``wec`` row of an ingest credential, and which rows the receiver can't tell apart."""

from typing import Any

import pytest
from pydantic import ValidationError

from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.orgs.wec import WecIdentity, clash, compile_wec
from dfe_engine.settings import WecSettings

KERBEROS = {
    "realm": "CORP.ACME.EXAMPLE",
    "account": "svc-dfe-wec",
    "passwords_secret": "vault:secret/wec:passwords",
}
CA = "/etc/dfe-receiver/wec/acme-issuing-ca.pem"
EVERY = ["*.corp.acme.example"]


def _row(**fields: Any) -> WecIdentity:
    return WecIdentity.model_validate({"kerberos": KERBEROS, "names": EVERY, **fields})


def _cert(*names: str, ca: str = CA) -> WecIdentity:
    return WecIdentity.model_validate({"ca_files": [ca], "names": list(names)})


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({"kerberos": KERBEROS, "names": EVERY}, ""),
        ({"ca_files": [CA], "names": EVERY, "denied": ["old.corp.acme.example", "a" * 64]}, ""),
        ({"kerberos": KERBEROS | {"passwords_secret": "file:/run/wec"}, "names": EVERY}, ""),
        ({"kerberos": KERBEROS, "ca_files": [CA], "names": EVERY}, "set one of"),
        ({"names": EVERY}, "set one of"),
        ({"kerberos": KERBEROS, "names": []}, "at least 1"),
        ({"kerberos": KERBEROS, "names": ["SRV1.corp.acme.example"]}, "in lower case"),
        ({"kerberos": KERBEROS, "names": ["*.corp.*"]}, "in lower case"),
        ({"kerberos": KERBEROS, "names": ["srv[12].corp"]}, "in lower case"),
        ({"kerberos": KERBEROS, "names": EVERY, "denied": ["NOPE"]}, "SHA-256"),
        ({"kerberos": KERBEROS, "names": ["..."]}, "in lower case"),
        ({"kerberos": KERBEROS, "names": ["a" * 254]}, "at most 253"),
        ({"kerberos": KERBEROS, "names": ["a"] * 1000}, ""),
        ({"kerberos": KERBEROS, "names": ["a"] * 1001}, "at most 1000"),
        ({"ca_files": ["ca.pem"], "names": EVERY}, "absolute path"),
        ({"ca_files": ["/etc//ca.pem"], "names": EVERY}, "absolute path"),
        ({"ca_files": ["//etc/ca.pem"], "names": EVERY}, "absolute path"),
        ({"ca_files": ["/etc/../ca.pem"], "names": EVERY}, "absolute path"),
        ({"ca_files": ["/etc/ca.pem/"], "names": EVERY}, "absolute path"),
        ({"ca_files": ["/etc/ca\n.pem"], "names": EVERY}, "printable"),
        ({"kerberos": KERBEROS | {"salt": ""}, "names": EVERY}, "at least 1"),
        ({"kerberos": KERBEROS | {"account": "svc\x07"}, "names": EVERY}, "printable"),
        ({"kerberos": KERBEROS | {"account": " svc"}, "names": EVERY}, "printable"),
        ({"kerberos": KERBEROS | {"realm": "A" * 513}, "names": EVERY}, "at most 512"),
    ],
)
def test_a_row_the_receiver_would_not_load_is_refused(row, reason):
    if not reason:
        WecIdentity.model_validate(row)
        return
    with pytest.raises(ValidationError, match=reason):
        WecIdentity.model_validate(row)


@pytest.mark.parametrize("password", ["hunter2-Tr0ub4dor", "vault:secret/hunter2", "Vault:a:b", ""])
def test_a_password_in_place_of_a_reference_is_refused_and_never_repeated(password):
    with pytest.raises(ValidationError) as refused:
        _row(kerberos=KERBEROS | {"passwords_secret": password})

    assert "not a secret reference" in str(refused.value)
    assert not password or password not in str(refused.value)


@pytest.mark.parametrize("field", ["ca_files", "names", "denied"])
def test_a_key_pasted_into_a_list_is_never_repeated(field):
    pasted = "-----BEGIN PRIVATE KEY-----hunter2"
    row = {"ca_files": [CA], "names": EVERY, "denied": []}

    with pytest.raises(ValidationError) as refused:
        WecIdentity.model_validate(row | {field: [*row[field], pasted]})

    assert "hunter2" not in str(refused.value)
    assert refused.value.errors()[0]["loc"] == (field, len(row[field]))


@pytest.mark.parametrize(
    ("row", "other", "field"),
    [
        (
            _row(),
            _row(kerberos=KERBEROS | {"realm": "corp.acme.example"}, names=["b"]),
            "wec.kerberos.account",
        ),
        (_row(), _row(kerberos=KERBEROS | {"account": "svc-two"}), "wec.names"),
        (_row(names=["a"]), _row(kerberos=KERBEROS | {"account": "svc-two"}, names=["b"]), ""),
        (_row(), _row(kerberos=KERBEROS | {"account": "svc-two", "realm": "BETA.EXAMPLE"}), ""),
        (
            _row(kerberos=KERBEROS | {"salt": "S"}),
            _row(kerberos=KERBEROS | {"salt": "S", "account": "svc-two"}),
            "wec.kerberos.salt",
        ),
        (
            _row(),
            _row(kerberos=KERBEROS | {"account": "two", "salt": "CORP.ACME.EXAMPLEsvc-dfe-wec"}),
            "wec.kerberos.salt",
        ),
        (
            _row(kerberos=KERBEROS | {"salt": "S"}),
            _row(
                kerberos=KERBEROS
                | {"salt": "S", "account": "two", "passwords_secret": "bao:secret/wec:passwords"}
            ),
            "wec.kerberos.salt",
        ),
        (_row(), _cert(*EVERY), ""),
        (_cert(*EVERY), _cert(*EVERY, ca="/etc/other.pem"), ""),
        (_cert(*EVERY), _cert("srv1.corp.acme.example"), "wec.names"),
        (_cert("srv1.corp.acme.example"), _cert(*EVERY), "wec.names"),
        (_cert("srv*.acme.example"), _cert("*1.acme.example"), "wec.names"),
        (_cert("srv*"), _cert("dc*"), ""),
        (_cert("*.acme.example"), _cert("*.beta.example"), ""),
        (_cert("aa*aa"), _cert("aaa"), ""),
        (_cert("a.example", "b.example"), _cert("b.example"), "wec.names"),
        (_cert("a.example"), _cert("b.example"), ""),
    ],
)
def test_two_rows_whose_hosts_the_receiver_could_not_tell_apart_clash(row, other, field):
    found = clash(row, other)

    assert (found[0] if found else "") == field


def _credential(name: str, row: WecIdentity) -> IngestCredential:
    return IngestCredential(name=name, org="acme", orgs=["acme"], default_org="acme", wec=row)


_NAMED = {"cert_file": "/c.pem", "key_file": "/k.pem"}
_BOTH = [_credential("b", _cert(*EVERY)), _credential("a", _row())]


@pytest.mark.parametrize(
    ("credentials", "settings", "bus", "store", "ports"),
    [
        ([], _NAMED, True, None, []),
        (_BOTH, {}, True, None, []),
        (_BOTH, {"cert_file": "/c.pem"}, True, None, []),
        (_BOTH, _NAMED, True, "kafka", [5986, 5987]),
        (_BOTH, _NAMED, False, "file", [5986, 5987]),
        (_BOTH[:1], _NAMED | {"certificate_port": 6987}, True, "kafka", [6987]),
        (_BOTH[1:], _NAMED | {"kerberos_port": 6986, "store": "file"}, True, "file", [6986]),
    ],
)
def test_the_listeners_follow_the_rows_and_the_certificate(
    credentials, settings, bus, store, ports
):
    blocks = compile_wec(credentials, WecSettings(**settings), bus=bus, deployment="")

    assert blocks.get("wec_store") == store
    assert blocks.get("wec_enabled", False) is bool(ports)
    assert "wec_deployment" not in blocks
    listeners = blocks.get("wec_listeners", [])
    assert [entry["bind_address"] for entry in listeners] == [f"0.0.0.0:{port}" for port in ports]
