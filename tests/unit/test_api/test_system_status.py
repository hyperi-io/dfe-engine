#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_system_status.py
#  Purpose:      GET /system/status reports a refused YAML write until its file writes again
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the engine keeps serving through shows on the status report and on its metrics.

Both triggers are real. A NEL character reads back from YAML as a line break, so a group
description holding one is refused rather than stored changed. The Kubernetes API is a
loopback stand-in holding no Secret, then one.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from scalo.metrics import create_metrics
from scalo.secrets import SecretsError

from dfe_engine.api.deps import _registries
from dfe_engine.kube_health import API_UP
from dfe_engine.orgs.ingest_tokens import mirror_bearer_tokens
from dfe_engine.yaml_health import WRITE_FAILURES
from tests.support.accounts import admin_on_its_own_password
from tests.support.local_kube_api import local_kube_api, mirror_for
from tests.support.reauth import create_app_without_reauth

STATUS = "/api/v1/system/status"
GROUPS = "/api/v1/auth/groups"


def _failures(manager, reason: str) -> float:
    for family in text_string_to_metric_families(manager.metrics_text):
        for sample in family.samples:
            if sample.name == WRITE_FAILURES and sample.labels.get("reason") == reason:
                return sample.value
    return 0.0


def test_a_refused_write_is_degraded_until_its_file_writes_again(
    client: TestClient, admin_headers: dict
):
    created = client.post(
        GROUPS, json={"name": "nel", "roles": [], "description": "before"}, headers=admin_headers
    )
    assert created.status_code == 201, created.text
    healthy = client.get(STATUS, headers=admin_headers)

    refused = client.put(f"{GROUPS}/nel", json={"description": "a\x85b"}, headers=admin_headers)
    degraded = client.get(STATUS, headers=admin_headers)
    kept = client.get(f"{GROUPS}/nel", headers=admin_headers)
    fixed = client.put(f"{GROUPS}/nel", json={"description": "after"}, headers=admin_headers)
    cleared = client.get(STATUS, headers=admin_headers)

    assert healthy.json() == {"status": "ok", "degraded": []}
    assert refused.status_code == 500, refused.text
    assert degraded.status_code == 200, degraded.text
    assert degraded.json()["status"] == "degraded"
    [condition] = degraded.json()["degraded"]
    assert condition["kind"] == "yaml_write"
    assert condition["target"].endswith("nel.yaml")
    assert condition["reason"] == "verify"
    assert kept.json()["description"] == "before"
    assert fixed.status_code == 200, fixed.text
    assert cleared.json() == {"status": "ok", "degraded": []}


def _api_up(manager, use: str) -> float | None:
    for family in text_string_to_metric_families(manager.metrics_text):
        for sample in family.samples:
            if sample.name == API_UP and sample.labels.get("use") == use:
                return sample.value
    return None


def test_a_broken_kubernetes_api_is_degraded_and_counted_until_it_answers(
    api_settings, admin_headers, tmp_path: Path
):
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    app = create_app_without_reauth(settings=api_settings, metrics_manager=manager)
    token = tmp_path / "sa-token"
    token.write_text("placeholder", encoding="utf-8")
    entries = {"http": "agent:token\n"}
    use = "bearer_token_mirror"

    try:
        with TestClient(app) as client, local_kube_api("placeholder") as kube:
            admin_on_its_own_password(app)
            mirror = mirror_for(kube, token)
            ready = client.get("/readyz").status_code
            with pytest.raises(SecretsError):
                mirror_bearer_tokens(entries, mirror)
            broken = client.get(STATUS, headers=admin_headers).json()
            down = _api_up(manager, use)
            still = client.get("/readyz").status_code
            kube.create_empty()
            mirror_bearer_tokens(entries, mirror)
            answered = client.get(STATUS, headers=admin_headers).json()
    finally:
        _registries.clear()

    assert broken["status"] == "degraded"
    [condition] = broken["degraded"]
    assert (condition["kind"], condition["target"], condition["reason"]) == (
        "kubernetes_api",
        use,
        "call_failed",
    )
    assert down == 0
    assert still == ready
    assert answered == {"status": "ok", "degraded": []}
    assert _api_up(manager, use) == 1


def test_the_status_report_needs_system_read(client: TestClient, viewer_headers: dict):
    assert client.get(STATUS).status_code == 401
    assert client.get(STATUS, headers=viewer_headers).status_code == 403


def test_a_refused_write_is_counted_on_the_engines_metrics(api_settings, admin_headers):
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    app = create_app_without_reauth(settings=api_settings, metrics_manager=manager)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            admin_on_its_own_password(app)
            client.post(GROUPS, json={"name": "nel", "roles": []}, headers=admin_headers)
            refused = client.put(
                f"{GROUPS}/nel", json={"description": "a\x85b"}, headers=admin_headers
            )
    finally:
        _registries.clear()

    assert refused.status_code == 500, refused.text
    assert _failures(manager, "verify") == 1.0
