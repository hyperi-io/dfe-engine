#  Project:      dfe-engine
#  File:         tests/unit/test_hyperdx/test_client.py
#  Purpose:      Tests for HyperDXClient (pure logic, no HTTP)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for HyperDXClient against the dfe-hyperdx fork's REAL API shape.

Tests that require a running HyperDX instance are marked with
``pytest.mark.skip``.  Only pure-logic methods (header minting) are tested here.
The breaker is covered against local listeners in ``test_client_breaker.py``.
"""

from __future__ import annotations

import pytest

from dfe_engine.hyperdx.client import HyperDXClient
from tests.support.refusing_api import LocalRefusingApi

# ---------------------------------------------------------------------------
# HyperDXClient construction + headers
# ---------------------------------------------------------------------------


class TestClientConstruction:
    def test_client_strips_trailing_slash(self):
        client = HyperDXClient(base_url="http://example.com/", api_key="key")
        assert client._base_url == "http://example.com"

    def test_headers_include_bearer(self):
        client = HyperDXClient(base_url="http://example.com", api_key="my-key")
        headers = client._headers()
        assert headers["Authorization"] == "Bearer my-key"
        assert headers["Content-Type"] == "application/json"

    def test_token_provider_wins_over_api_key(self):
        client = HyperDXClient(
            base_url="http://x",
            api_key="static-key",
            token_provider=lambda: "minted-jwt",
        )
        assert client._headers()["Authorization"] == "Bearer minted-jwt"

    def test_token_provider_called_per_headers_build(self):
        # a caching provider re-mints near expiry, so every call must consult it
        tokens = iter(["t1", "t2"])
        client = HyperDXClient(base_url="http://x", token_provider=lambda: next(tokens))
        assert client._headers()["Authorization"] == "Bearer t1"
        assert client._headers()["Authorization"] == "Bearer t2"

    def test_api_key_defaults_empty_without_provider(self):
        client = HyperDXClient(base_url="http://x")
        assert client._headers()["Authorization"] == "Bearer "


# ---------------------------------------------------------------------------
# Packs
# ---------------------------------------------------------------------------

_FAILED = [{"team": "acme", "kind": "search", "name": "late", "reason": "no such source"}]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"packs": [{"name": "bakery"}], "failed": _FAILED}, ([{"name": "bakery"}], _FAILED)),
        (200, {"packs": [], "failed": []}, ([], [])),
        (200, {"unexpected": True}, (None, None)),
        (200, {"packs": ["bakery", {"name": "cafe"}], "failed": ["x"]}, (None, None)),
        (200, {"packs": [{"digest": "1"}], "failed": []}, (None, [])),
        (500, {"message": "down"}, (None, None)),
    ],
    ids=[
        "answered",
        "nothing-held",
        "another-shape",
        "a-broken-entry",
        "an-unnamed-entry",
        "failed",
    ],
)
async def test_a_pack_call_returns_what_the_console_said_or_none(status, body, expected):
    api = LocalRefusingApi(body=body, status=status)
    api.start()
    try:
        client = HyperDXClient(base_url=api.base_url, api_key="k")
        listed = await client.list_packs()
        changed = [
            await HyperDXClient(base_url=api.base_url, api_key="k").put_pack("bakery", {}),
            await HyperDXClient(base_url=api.base_url, api_key="k").delete_pack("bakery"),
        ]
    finally:
        api.stop()

    assert (listed, changed) == (expected[0], [expected[1]] * 2)
    assert api.paths == ["/dfe/packs", "/dfe/packs/bakery", "/dfe/packs/bakery"]


# ---------------------------------------------------------------------------
# HTTP-dependent tests (skipped -- requires running HyperDX)
# ---------------------------------------------------------------------------


class TestGetTeam:
    @pytest.mark.skip(reason="Requires running HyperDX instance")
    async def test_get_team_jit_creates_default_team(self):
        pass


class TestInviteMemberHttp:
    @pytest.mark.skip(reason="Requires running HyperDX instance")
    async def test_invite_member_success(self):
        pass
