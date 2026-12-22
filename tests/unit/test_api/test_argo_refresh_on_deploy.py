#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_argo_refresh_on_deploy.py
#  Purpose:      A source deploy has Argo CD refresh the Applications it pushed to
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A deploy that writes an app's overlay asks Argo CD to re-read the repository for that app.

Real local deploy repo, real API. The cluster call is recorded, so what is pinned is
which Applications are named and that nothing is sent off Kubernetes.
"""

import threading

import pytest
from scalo.crypto import CryptoProfile

from dfe_engine.appmgmt import argo_refresh
from dfe_engine.outbound_tls import OutboundTls
from dfe_engine.settings import TlsExceptionSettings
from tests.unit.test_api.test_app_contracts import _deploy_vrl, _wire


def _set_state(client, headers, state: str) -> None:
    resp = client.patch("/api/v1/sources/edge", json={"state": state}, headers=headers)
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    ("target", "refreshed"), [("kubernetes", True), ("docker", False), ("unknown", False)]
)
def test_a_pass_refreshes_the_applications_it_pushed_only_on_kubernetes(
    client, app, admin_headers, tmp_path, monkeypatch, target, refreshed
):
    """Bringing the instance back writes its overlay, and removing it writes none to refresh."""
    _wire(app, tmp_path)
    assert _deploy_vrl(client, admin_headers, "edge").status_code == 200
    app.state.settings.deployment.target = target
    asked: list[list[str]] = []
    monkeypatch.setattr(
        argo_refresh, "refresh_in_background", lambda names, **_kw: asked.append(list(names))
    )

    _set_state(client, admin_headers, "dormant")
    assert asked == []

    _set_state(client, admin_headers, "active")
    assert asked == ([["dfe-transform-vrl-edge-values"]] if refreshed else [])


def test_a_deploy_does_not_wait_for_the_refresh(client, app, admin_headers, tmp_path, monkeypatch):
    _wire(app, tmp_path)
    assert _deploy_vrl(client, admin_headers, "edge").status_code == 200
    app.state.settings.deployment.target = "kubernetes"
    answered, refreshed = threading.Event(), threading.Event()

    def refused(names, **_kw):
        answered.wait(30)
        refreshed.set()
        return list(names)

    monkeypatch.setattr(argo_refresh, "refresh_applications", refused)

    _set_state(client, admin_headers, "dormant")
    _set_state(client, admin_headers, "active")
    assert not refreshed.is_set()

    answered.set()
    assert refreshed.wait(30)


def test_the_refresh_goes_out_on_the_settings_kubernetes_tls(
    client, app, admin_headers, tmp_path, monkeypatch
):
    _wire(app, tmp_path)
    assert _deploy_vrl(client, admin_headers, "edge").status_code == 200
    settings = app.state.settings
    settings.deployment.target = "kubernetes"
    settings.tls_exceptions = {
        "kubernetes": TlsExceptionSettings(
            name="rsa-apiserver",
            reason="the API server serves an RSA chain",
            signatures="public_pki",
        )
    }
    postures: list[OutboundTls] = []
    monkeypatch.setattr(
        argo_refresh,
        "refresh_in_background",
        lambda names, *, tls: postures.append(tls),
    )

    _set_state(client, admin_headers, "dormant")
    _set_state(client, admin_headers, "active")

    assert postures == [settings.outbound_tls("kubernetes")]
    assert postures[0].profile is CryptoProfile.CNSA2
    assert postures[0].exception is not None
    assert postures[0].exception.name == "rsa-apiserver"
