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

from dfe_engine.outbound_tls import PUBLIC_REST, OutboundTls, exception_config

CORP = TlsException("corp-proxy", "the proxy re-signs with P-256", signatures="public_pki")


@pytest.mark.parametrize(
    ("posture", "url", "expected"),
    [
        (OutboundTls(), "https://api.github.com/repos/acme/deploy/pulls", PUBLIC_REST),
        (OutboundTls(), "https://ghcr.io", PUBLIC_REST),
        (OutboundTls(), "https://GHCR.io:443/v2/", PUBLIC_REST),
        (OutboundTls(), "https://git.example.com", None),
        (OutboundTls(), "https://ghcr.io.example.com", None),
        (OutboundTls(), "https://ghe.corp/api/v3", None),
        (OutboundTls(exception=CORP), "https://api.github.com", CORP),
        (OutboundTls(profile=CryptoProfile.PUBLIC_WEB), "https://ghcr.io", None),
        (OutboundTls(profile=CryptoProfile.CNSA2_STRICT), "https://ghcr.io", PUBLIC_REST),
    ],
    ids=[
        "github-api",
        "ghcr",
        "host-case-and-port",
        "self-hosted",
        "lookalike-host",
        "enterprise-github",
        "operator-wins",
        "public-web-takes-it-already",
        "strict-is-left-to-refuse",
    ],
)
def test_public_rest_goes_to_github_and_ghcr_unless_the_operator_chose_otherwise(
    posture, url, expected
):
    assert posture.for_url(url).exception == expected


def test_an_exception_survives_the_config_mapping_scalo_reads():
    assert exception_from_config(exception_config(PUBLIC_REST)) == PUBLIC_REST


def test_a_profile_that_already_takes_the_exception_refuses_it():
    posture = OutboundTls(profile=CryptoProfile.PUBLIC_WEB, exception=PUBLIC_REST)

    with pytest.raises(ValueError, match="already in profile public-web"):
        posture.context()


def test_cnsa2_strict_takes_no_exception():
    posture = OutboundTls(profile=CryptoProfile.CNSA2_STRICT, exception=PUBLIC_REST)

    with pytest.raises(ValueError, match="strict"):
        posture.context()
