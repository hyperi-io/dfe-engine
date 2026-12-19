#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_git_repo_tls.py
#  Purpose:      The sigma git-repo provider's HTTPS clone and fetch run on the engine's TLS profile
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Real git over HTTPS on loopback, against a rules repo whose chain says which TLS profile connected."""

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from dulwich import porcelain
from fastapi import Request
from scalo.crypto import CryptoProfile

from dfe_engine.api.v1.sigma import _make_provider
from dfe_engine.outbound_tls import PUBLIC_REST, OutboundTls
from dfe_engine.settings import DFESettings
from dfe_engine.sigma.providers import (
    GitRepoProvider,
    ProviderConfig,
    ProviderKind,
    build_provider,
)
from tests.support.git_https import https_git_server

_RULE_ID = "11111111-1111-1111-1111-111111111111"
_RULE = f"""title: Sample
id: {_RULE_ID}
status: experimental
logsource:
    category: process_creation
    product: windows
detection:
    selection:
        Image|endswith: \\evil.exe
    condition: selection
level: high
"""


def _rules_repo(path: Path) -> str:
    """A rules repo holding one sigma rule. Returns its branch."""
    porcelain.init(str(path))
    rule = path / "rules" / "a.yml"
    rule.parent.mkdir(parents=True)
    rule.write_text(_RULE, encoding="utf-8")
    porcelain.add(str(path), paths=[str(rule)])
    porcelain.commit(str(path), message=b"seed", author=b"t <t@t>", committer=b"t <t@t>")
    return porcelain.active_branch(str(path)).decode()


def _config(url: str, branch: str) -> ProviderConfig:
    return ProviderConfig(
        name="rules",
        kind=ProviderKind.GIT_REPO,
        options={"url": url, "branch": branch, "subdir": "rules"},
    )


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.parametrize(
    ("p256", "tls", "connects"),
    [
        pytest.param(True, None, False, id="p256-default-cnsa2-refused"),
        pytest.param(True, OutboundTls(), False, id="p256-cnsa2-refused"),
        pytest.param(True, OutboundTls(exception=PUBLIC_REST), True, id="p256-public-rest-taken"),
        pytest.param(False, OutboundTls(), True, id="p384-cnsa2-taken"),
    ],
)
async def test_a_https_rules_repo_handshakes_on_the_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    p256: bool,
    tls: OutboundTls | None,
    connects: bool,
) -> None:
    """Both the first clone and every later fetch take the profile, never Python's default."""
    source = tmp_path / "source"
    branch = _rules_repo(source)
    cache = tmp_path / "cache"
    if op == "fetch":
        cache.mkdir()
        porcelain.clone(str(source), str(cache / "rules"), branch=branch.encode())
    (tmp_path / "pki").mkdir()
    with https_git_server(source, tmp_path / "pki", monkeypatch, p256=p256) as url:
        config = _config(url, branch)
        if tls is None:
            provider = build_provider(config, work_dir=cache)
        else:
            provider = build_provider(config, work_dir=cache, tls=tls)
        if not connects:
            with pytest.raises(RuntimeError, match="SSL"):
                await provider.fetch()
            return
        docs = await provider.fetch()
    assert [doc.id for doc in docs] == [_RULE_ID]


_FORGE_EXCEPTION = {"name": "corp-forge", "reason": "RSA chain", "signatures": "public_pki"}


@pytest.mark.parametrize(
    ("profile", "exceptions"),
    [
        pytest.param(CryptoProfile.CNSA2, {"forge": _FORGE_EXCEPTION}, id="forge-exception-unused"),
        pytest.param(CryptoProfile.CNSA2_STRICT, {}, id="strict-profile-carried"),
    ],
)
def test_the_api_builds_the_provider_on_the_profile_alone(
    profile: CryptoProfile, exceptions: dict
) -> None:
    """A rules repo is not the operator's forge, so the forge's exception must not widen it."""
    settings = DFESettings(env="test", crypto_profile=profile, tls_exceptions=exceptions)
    state = SimpleNamespace(settings=settings)
    request = cast(Request, SimpleNamespace(app=SimpleNamespace(state=state)))

    provider = _make_provider(request, _config("https://github.com/SigmaHQ/sigma", "master"))

    assert isinstance(provider, GitRepoProvider)
    assert provider._tls == OutboundTls(profile)
