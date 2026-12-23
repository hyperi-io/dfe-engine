#  Project:      dfe-engine
#  File:         tests/unit/test_outbound_tls.py
#  Purpose:      The TLS posture of an outbound connection and its named exception
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The posture an outbound connection takes: the profile, and the exception its peer needs."""

import pytest
from scalo.crypto import CryptoProfile, TlsException, exception_from_config
from scalo.http import HttpClient
from scalo.http.origins import OriginError

from dfe_engine.outbound_tls import (
    GHCR_BLOB_ORIGIN,
    PUBLIC_REST,
    OutboundTls,
    kafka_tls_section,
    registry_origins,
)

CORP = TlsException("corp-proxy", "the proxy re-signs with P-256", signatures="public_pki")


@pytest.mark.parametrize(
    ("posture", "url", "expected"),
    [
        (OutboundTls(), "https://api.github.com/repos/acme/deploy/pulls", PUBLIC_REST),
        (OutboundTls(), "https://github.com/acme/deploy.git", PUBLIC_REST),
        (OutboundTls(), "https://gitlab.com/acme/deploy.git", PUBLIC_REST),
        (OutboundTls(), "https://ghcr.io", PUBLIC_REST),
        (OutboundTls(), "https://valhalla.nextron-systems.com", PUBLIC_REST),
        (OutboundTls(), "https://GHCR.io:443/v2/", PUBLIC_REST),
        (OutboundTls(), "https://git.example.com", None),
        (OutboundTls(), "https://ghcr.io.example.com", None),
        (OutboundTls(), "https://ghe.corp/api/v3", None),
        (OutboundTls(exception=CORP), "https://api.github.com", CORP),
        (OutboundTls(profile=CryptoProfile.PUBLIC_WEB), "https://ghcr.io", None),
        (OutboundTls(profile=CryptoProfile.CNSA2_STRICT), "https://ghcr.io", PUBLIC_REST),
        (OutboundTls(), "https://abc.us-west-2.aws.clickhouse.cloud:8443", PUBLIC_REST),
        (OutboundTls(), "https://clickhouse.cloud.example.com", None),
        (OutboundTls(exception=CORP), "https://abc.aws.clickhouse.cloud", CORP),
    ],
    ids=[
        "github-api",
        "github-git",
        "gitlab-git",
        "ghcr",
        "valhalla",
        "host-case-and-port",
        "self-hosted",
        "lookalike-host",
        "enterprise-github",
        "operator-wins",
        "public-web-takes-it-already",
        "strict-is-left-to-refuse",
        "clickhouse-cloud",
        "clickhouse-cloud-lookalike",
        "clickhouse-operator-wins",
    ],
)
def test_public_rest_goes_to_public_services_unless_the_operator_chose_otherwise(
    posture, url, expected
):
    assert posture.for_url(url).exception == expected


@pytest.mark.parametrize("exception", [PUBLIC_REST, CORP], ids=["built-in", "operator"])
def test_an_exception_survives_the_kafka_section_scalo_reads(exception):
    assert exception_from_config(kafka_tls_section(exception)["exception"]) == exception


def test_the_kafka_section_names_a_built_in_alone_and_is_empty_without_one():
    assert kafka_tls_section(PUBLIC_REST) == {"exception": "public-rest"}
    assert kafka_tls_section(None) == {}


def test_a_profile_that_already_takes_the_exception_refuses_it():
    posture = OutboundTls(profile=CryptoProfile.PUBLIC_WEB, exception=PUBLIC_REST)

    with pytest.raises(ValueError, match="already in profile public-web"):
        posture.context()


def test_cnsa2_strict_takes_no_exception():
    posture = OutboundTls(profile=CryptoProfile.CNSA2_STRICT, exception=PUBLIC_REST)

    with pytest.raises(ValueError, match="strict"):
        posture.context()


def test_an_exception_client_needs_its_origins():
    with pytest.raises(ValueError, match="needs the URLs"):
        OutboundTls(exception=CORP).http_kwargs()


def test_a_cnsa2_client_takes_no_origins():
    assert "origins" not in OutboundTls().http_kwargs("https://git.example.com")


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://ghcr.io", ("https://ghcr.io", GHCR_BLOB_ORIGIN)),
        ("https://GHCR.io", ("https://GHCR.io", GHCR_BLOB_ORIGIN)),
        ("https://registry.example.com", ("https://registry.example.com",)),
        ("https://ghcr.io.example.com", ("https://ghcr.io.example.com",)),
    ],
)
def test_ghcr_adds_its_blob_host_to_the_registry_origins(base_url, expected):
    assert registry_origins(base_url) == expected


def test_a_real_client_refuses_a_host_outside_its_origins():
    client = HttpClient(
        retries=0, **OutboundTls(exception=CORP).http_kwargs("https://graph.example.com")
    )

    with pytest.raises(OriginError):
        client.get("https://other.example.org/")
