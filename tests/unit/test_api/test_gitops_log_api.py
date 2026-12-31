"""GET /api/v1/gitops/log - flat + grouped audit log."""

from __future__ import annotations

import pytest

from dfe_engine.api.deps import _registries
from dfe_engine.api.errors import DEPLOY_REPO_CHANGED_MESSAGE, GITOPS_UNRECOVERED_MESSAGE
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.governance import PolicyStore
from dfe_engine.source.registry import SourceRegistry
from tests.support.held_clone import hold, no_reset


def _wire_gitcrud(app, tmp_path):
    # dev posture: these assert audit-log mechanics over direct commits. Prod+team
    # would route writes to a review PR (covered in test_auto_merge_api.py).
    app.state.settings.env = "dev"
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    gc = GitCrud(repo, default_registry())
    app.state.gitcrud = gc
    app.state.policy_store = PolicyStore(gc)
    return gc


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_a_write_to_a_held_clone_is_503_then_409_then_lands(
    client, app, admin_headers, tmp_path, method
):
    """The route itself answers the PUT's conflict, and the app-wide handler the DELETE's."""
    gc = _wire_gitcrud(app, tmp_path)
    path = "/api/v1/helm/files/receiver-default/vars/keda.maxReplicas"
    stored = {"keda": {"maxReplicas": 5, "minReplicas": 1}}
    gc.put("helmvars", "receiver-default", stored, "seed")
    hold(gc.repo, {"values/receiver-default.yaml": "keda:\n  maxReplicas: 99\n"})

    def send():
        body = {"json": {"value": 10}} if method == "PUT" else {}
        return client.request(method, path, headers=admin_headers, **body)

    with no_reset():
        held = send()
    assert held.status_code == 503, held.text
    wait = held.headers["Retry-After"]
    assert held.json()["detail"] == GITOPS_UNRECOVERED_MESSAGE.format(seconds=wait)

    conflict = send()
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "conflict"
    told = conflict.json()["detail"]
    if method == "DELETE":
        assert told == DEPLOY_REPO_CHANGED_MESSAGE
    else:
        assert told.endswith("Read it again, then resend the change")
    assert gc.get("helmvars", "receiver-default") == stored

    landed = send()
    assert landed.status_code == 200, landed.text
    left = {"minReplicas": 1} | ({"maxReplicas": 10} if method == "PUT" else {})
    assert gc.get("helmvars", "receiver-default")["keda"] == left


class TestGitopsLogApi:
    def test_503_when_not_configured(self, client, admin_headers):
        resp = client.get("/api/v1/gitops/log", headers=admin_headers)
        assert resp.status_code == 503

    def test_flat_log_after_writes(self, client, app, admin_headers, tmp_path):
        _wire_gitcrud(app, tmp_path)
        put = client.put(
            "/api/v1/helm/files/receiver-default/vars/keda.maxReplicas",
            json={"value": 10},
            headers=admin_headers,
        )
        assert put.status_code == 200
        resp = client.get("/api/v1/gitops/log", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["next_before"] is None
        assert len(body["entries"]) == 1
        entry = body["entries"][0]
        assert entry["scope"] == "receiver-default"
        assert entry["ctype"] == "cfg"
        assert entry["conforming"] is True
        assert entry["state"] == "committed"
        assert entry["resources"] == ["helmvars/receiver-default"]

    def test_grouped_log(self, client, app, admin_headers, tmp_path):
        _wire_gitcrud(app, tmp_path)
        for path in ("keda.maxReplicas", "keda.minReplicas"):
            client.put(
                f"/api/v1/helm/files/receiver-default/vars/{path}",
                json={"value": 3},
                headers=admin_headers,
            )
        resp = client.get(
            "/api/v1/gitops/log",
            params={"group_by": "scope"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        groups = resp.json()["groups"]
        assert len(groups) == 1
        assert groups[0]["key"] == "receiver-default"
        assert groups[0]["count"] == 2
        assert groups[0]["latest"]["ctype"] == "cfg"

    def test_bad_group_by_rejected(self, client, app, admin_headers, tmp_path):
        _wire_gitcrud(app, tmp_path)
        resp = client.get(
            "/api/v1/gitops/log",
            params={"group_by": "nope"},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_unknown_cursor_rejected(self, client, app, admin_headers, tmp_path):
        _wire_gitcrud(app, tmp_path)
        client.put(
            "/api/v1/helm/files/receiver-default/vars/keda.maxReplicas",
            json={"value": 10},
            headers=admin_headers,
        )
        resp = client.get(
            "/api/v1/gitops/log",
            params={"before": "deadbeef" * 5},
            headers=admin_headers,
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "unknown_cursor"

    def test_a_source_and_a_helm_var_name_one_user_one_way(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire_gitcrud(app, tmp_path)
        previous = _registries["source"]
        _registries["source"] = SourceRegistry(
            crud=gc, posture=WritePosture(environment="dev", mode="team")
        )
        try:
            created = client.post(
                "/api/v1/sources",
                json={"source": "fw-logs", "match": {"field": "tags.type", "value": "fw-logs"}},
                headers=admin_headers,
            )
            assert created.status_code == 201, created.text
            deleted = client.delete("/api/v1/sources/fw-logs", headers=admin_headers)
            assert deleted.status_code == 200, deleted.text
            put = client.put(
                "/api/v1/helm/files/receiver-default/vars/keda.maxReplicas",
                json={"value": 10},
                headers=admin_headers,
            )
            assert put.status_code == 200, put.text

            resp = client.get("/api/v1/gitops/log", headers=admin_headers)
        finally:
            _registries["source"] = previous

        assert resp.status_code == 200, resp.text
        entries = resp.json()["entries"]
        actors = [e["actor"] for e in entries if "sources/fw-logs" in e["resources"]]
        assert actors == ["admin", "admin"]
        assert {e["actor"] for e in entries} == {"admin"}, entries
