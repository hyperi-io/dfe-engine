#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_sigma_propagate.py
#  Purpose:      API tests for sigma propagation (selected rules -> rules + hunts)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""End-to-end sigma propagation API via TestClient - real gitcrud + registries.

A local-files provider (no network) imports a rule into the real gitcrud
catalogue. The rule is selected, then POST /sigma/propagate generates a DFE rule
over the source's table + a per-source hunt. No live ClickHouse.
"""

import pytest

from dfe_engine.api.deps import _registries
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.hunts.deploy_repo import DeployRepoStore
from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry
from dfe_engine.hunts.rule_registry import RuleRegistry
from tests.support.held_callers import caller_in_group, define_role
from tests.support.meta_schemas import write_meta_schema
from tests.support.results_tables import INSERT_COLUMNS

pytestmark = pytest.mark.usefixtures("customer_orgs")

_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"
_BINDING = f"sigma_windows-audit_{_ID.replace('-', '')}"


@pytest.fixture
def sigma_enabled() -> bool:
    """The sigma routes mount only on a deployment that enables them."""
    return True


def _wire_gitcrud(app, tmp_path):
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    gc = GitCrud(repo, default_registry())
    app.state.gitcrud = gc
    # A dev posture, so the sigma writes these tests make land on main, not a review branch.
    app.state.settings.env = "dev"
    return gc


def _add_windows_source(name: str = "windows-audit") -> None:
    schema = write_meta_schema(schemas_dir=_registries["meta_schema"]._directory, name="windows")
    _registries["source"].save_source(
        {
            "source": name,
            "enabled": True,
            "match": {"field": "tags.collector.type", "value": name},
            "schema": {"meta_schema": schema, "engine": "MergeTree"},
            "views": [
                {
                    "standard": "sigma",
                    "taxonomy": "windows",
                    "custom_mappings": {"Image": {"json_path": "Image"}},
                }
            ],
        }
    )


def _rule_yaml() -> str:
    return f"""title: Suspicious Certutil
id: {_ID}
status: experimental
logsource:
    category: process_creation
    product: windows
detection:
    selection:
        Image|endswith: \\certutil.exe
    condition: selection
level: high
date: 2022-01-01
modified: 2023-05-01
"""


def _seed_selected(client, headers, tmp_path) -> None:
    """Import a rule via a local-files provider and select it (real catalogue)."""
    import_dir = tmp_path / "import"
    import_dir.mkdir(exist_ok=True)
    (import_dir / "a.yml").write_text(_rule_yaml(), encoding="utf-8")
    client.post(
        "/api/v1/sigma/providers",
        json={"name": "files", "kind": "local_files", "options": {"directory": str(import_dir)}},
        headers=headers,
    )
    synced = client.post("/api/v1/sigma/providers/files/sync?wait=30", headers=headers)
    assert synced.status_code == 200, synced.text
    sel = client.post(f"/api/v1/sigma/catalogue/{_ID}/select", headers=headers)
    assert sel.status_code == 200, sel.text


# -- Gate / auth ---------------------------------------------


def test_propagate_requires_auth(client):
    assert client.post("/api/v1/sigma/propagate").status_code == 401
    assert client.get("/api/v1/sigma/bindings").status_code == 401


def test_propagate_503_when_gitops_disabled(client, admin_headers):
    resp = client.post("/api/v1/sigma/propagate", headers=admin_headers)
    assert resp.status_code == 503
    assert resp.json()["code"] == "not_configured"


def test_viewer_cannot_propagate(client, app, viewer_headers, tmp_path):
    _wire_gitcrud(app, tmp_path)
    assert client.post("/api/v1/sigma/propagate", headers=viewer_headers).status_code == 403
    assert (
        client.delete(f"/api/v1/sigma/bindings/{_BINDING}", headers=viewer_headers).status_code
        == 403
    )


# -- Propagate -> bindings -> hunt (Task A + B + C) ----------


def test_propagate_generates_binding_and_hunt(client, app, admin_headers, tmp_path):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)

    resp = client.post(
        "/api/v1/sigma/propagate", json={"hunt_customers": ["acme"]}, headers=admin_headers
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "completed"
    report = body["report"]
    assert report["created"] == [_BINDING]
    assert report["hunts_touched"] == ["sigma_hunt_windows-audit"]

    # the generated DFE rule targets the sigma view + carries the back-ref
    rule = client.get(f"/api/v1/rules/{_BINDING}", headers=admin_headers).json()
    assert rule["source_table"] == "windows-audit"
    assert "CAST(_json.`Image` AS Nullable(String))) LIKE" in rule["where_clause"]

    # the per-source hunt includes the binding
    hunt = client.get("/api/v1/hunts/sigma_hunt_windows-audit", headers=admin_headers).json()
    assert [r["rule_name"] for r in hunt["rules"]] == [_BINDING]
    assert hunt["customers"] == ["acme"]
    assert hunt["customer_tenant_ids"] == {"acme": ["acme"]}

    # bindings list + get
    listing = client.get("/api/v1/sigma/bindings", headers=admin_headers).json()
    assert listing["total_size"] == 1
    assert listing["items"][0]["rule_id"] == _BINDING
    assert listing["items"][0]["drift"] is False

    got = client.get(f"/api/v1/sigma/bindings/{_BINDING}", headers=admin_headers)
    assert got.status_code == 200
    assert got.json()["sigma_rule_id"] == _ID
    assert got.json()["hunts"] == ["sigma_hunt_windows-audit"]


@pytest.mark.parametrize("target", ["alerts", "dfe.alerts"])
def test_a_new_hunts_results_table_is_fenced(
    client, app, admin_headers, tmp_path, results_tables, target
):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)
    results_tables.hold("alerts")

    resp = client.post(
        "/api/v1/sigma/propagate", json={"hunt_target_table": target}, headers=admin_headers
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["report"]["hunts_touched"] == ["sigma_hunt_windows-audit"]
    assert results_tables.fenced == [("dfe", "alerts")]


def test_a_results_table_the_runner_cannot_write_to_stops_the_run(
    client, app, admin_headers, tmp_path, results_tables
):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)
    results_tables.hold("alerts", columns=["rule_id"])

    resp = client.post(
        "/api/v1/sigma/propagate", json={"hunt_target_table": "alerts"}, headers=admin_headers
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "invalid_target"
    assert "dfe.alerts lacks the columns" in resp.json()["detail"]
    assert results_tables.fenced == []
    assert client.get("/api/v1/sigma/bindings", headers=admin_headers).json()["items"] == []


@pytest.mark.parametrize("named_by", ["hunt", "rule"])
@pytest.mark.parametrize("reads", [True, False], ids=["reads hunts", "refused hunts"])
@pytest.mark.parametrize(
    ("columns", "enabled", "status", "fenced"),
    [
        pytest.param(INSERT_COLUMNS, True, 200, [("dfe", "alerts")], id="fits"),
        pytest.param(["rule_id"], True, 422, [], id="lacks-columns"),
        pytest.param(["rule_id"], False, 200, [], id="disabled"),
    ],
)
def test_a_results_table_a_stored_hunt_names_is_checked(
    client,
    app,
    api_settings,
    admin_headers,
    tmp_path,
    results_tables,
    columns,
    enabled,
    status,
    fenced,
    reads,
    named_by,
):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)
    assert client.post("/api/v1/sigma/propagate", headers=admin_headers).status_code == 200
    hunts = _registries["hunt_configs"]
    stored = hunts.get("sigma_hunt_windows-audit")
    stored |= {"enabled": enabled}
    if named_by == "hunt":
        stored |= {"global_target_table_name": "alerts"}
    else:
        stored |= {"rules": [{"rule_name": _BINDING, "target_table_name": "alerts"}]}
    hunts.save("sigma_hunt_windows-audit", stored, created_by="a")
    results_tables.hold("alerts", columns=columns)
    grants = ["sigma:write", *(["hunt:read"] if reads else [])]
    define_role(app, "propagator", grants, scoped=False)
    caller = caller_in_group(app, api_settings, "p1", roles=["propagator"], org_ids=[])
    hunt_url = "/api/v1/hunts/sigma_hunt_windows-audit"
    assert caller.get(hunt_url).status_code == (200 if reads else 403)

    resp = caller.post("/api/v1/sigma/propagate")

    assert resp.status_code == status, resp.text
    if status == 422:
        assert resp.json()["code"] == "invalid_target"
        told = resp.json()["detail"]
        assert ("dfe.alerts lacks the columns" in told) is reads
        assert reads or not any(word in told for word in ("alerts", *INSERT_COLUMNS)), told
    assert results_tables.fenced == fenced


def test_a_run_that_binds_no_hunt_leaves_the_results_table_alone(
    client, app, admin_headers, tmp_path, results_tables
):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)

    resp = client.post(
        "/api/v1/sigma/propagate",
        json={"hunt_target_table": "absent", "create_hunts": False},
        headers=admin_headers,
    )

    assert resp.status_code == 200, resp.text
    assert results_tables.fenced == []


def test_propagate_poll_endpoint(client, app, admin_headers, tmp_path):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)

    submitted = client.post("/api/v1/sigma/propagate?wait=0", headers=admin_headers)
    assert submitted.status_code == 200
    task_id = submitted.json()["task_id"]

    polled = client.get(f"/api/v1/sigma/propagations/{task_id}", headers=admin_headers)
    assert polled.status_code == 200
    assert polled.json()["task_id"] == task_id
    assert client.get("/api/v1/sigma/propagations/nope", headers=admin_headers).status_code == 404


def test_propagate_reports_drift_and_force(client, app, admin_headers, tmp_path):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)
    client.post("/api/v1/sigma/propagate", headers=admin_headers)

    # adopt the sigma rule (local edit) -> a plain re-propagate skips the binding
    client.post(f"/api/v1/sigma/catalogue/{_ID}/adopt", headers=admin_headers)
    again = client.post("/api/v1/sigma/propagate", headers=admin_headers).json()
    assert [s["rule_id"] for s in again["report"]["skipped_drifted"]] == [_BINDING]
    assert client.get("/api/v1/sigma/bindings", headers=admin_headers).json()["items"][0]["drift"]

    forced = client.post(
        "/api/v1/sigma/propagate", json={"force": True}, headers=admin_headers
    ).json()
    assert forced["report"]["updated"] == [_BINDING]


def test_delete_binding_unlinks_hunt(client, app, admin_headers, tmp_path):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)
    client.post("/api/v1/sigma/propagate", headers=admin_headers)

    deleted = client.delete(f"/api/v1/sigma/bindings/{_BINDING}", headers=admin_headers)
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/rules/{_BINDING}", headers=admin_headers).status_code == 404
    # the emptied per-source hunt is gone
    assert (
        client.get("/api/v1/hunts/sigma_hunt_windows-audit", headers=admin_headers).status_code
        == 404
    )


def test_delete_unknown_binding_404(client, app, admin_headers, tmp_path):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    resp = client.delete(f"/api/v1/sigma/bindings/{_BINDING}", headers=admin_headers)
    assert resp.status_code == 404


def test_get_binding_404_for_missing(client, app, admin_headers, tmp_path):
    _wire_gitcrud(app, tmp_path)
    assert (
        client.get(f"/api/v1/sigma/bindings/{_BINDING}", headers=admin_headers).status_code == 404
    )


# -- Review routing (production+team) ------------------------


class _RecordingForge:
    """ForgeProvider double: one PR per review branch, numbered in order."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        self.calls.append({"head": head, "base": base, "title": title, "body": body})
        number = len(self.calls)
        return PullRequest(number=number, url=f"http://forge/pr/{number}", branch=head)


def _rebind(crud, *, environment: str, mode: str, forge=None) -> None:
    """Point the app's rule + hunt registries at the deploy repo, at one posture.

    Closes what it replaces: the lifespan built directory-backed registries with
    background refresh threads, and the shutdown only closes what is in the dict.
    """
    replacements = {
        "hunt_configs": HuntConfigRegistry(
            deploy_repo=DeployRepoStore(
                crud, "hunts", environment=environment, mode=mode, forge=forge
            )
        ),
        "rules": RuleRegistry(
            deploy_repo=DeployRepoStore(
                crud, "rules", environment=environment, mode=mode, forge=forge
            )
        ),
    }
    for key, registry in replacements.items():
        previous = _registries.get(key)
        if previous is not None:
            previous.close()
        _registries[key] = registry


def test_propagate_sets_the_review_header_and_reports_every_pr(
    client, app, admin_headers, tmp_path
):
    """A 200 with created bindings, while every one of them sits unmerged."""
    crud = _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)
    _rebind(crud, environment="production", mode="team", forge=_RecordingForge())

    resp = client.post("/api/v1/sigma/propagate", headers=admin_headers)

    assert resp.status_code == 200, resp.text
    assert resp.headers["X-DFE-Review-Required"] == "true"
    assert resp.headers["X-DFE-PR-Url"] == "http://forge/pr/1"
    report = resp.json()["report"]
    assert report["created"] == [_BINDING]
    assert report["review_required"] is True
    assert report["pr_urls"] == ["http://forge/pr/1", "http://forge/pr/2"]
    assert len(report["review_branches"]) == 2
    # main never got the binding, so the hunt runner's git-sync does not serve it
    assert not (crud.repo_path / "config" / "rules" / f"{_BINDING}.yaml").exists()


def test_a_propagate_stopped_by_a_failed_write_still_reports_its_pr(
    client, app, admin_headers, tmp_path, monkeypatch
):
    """The hunt write fails after the binding rule opened its PR, and the response names that PR."""
    crud = _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)
    _rebind(crud, environment="production", mode="team", forge=_RecordingForge())

    def refuse(*_args, **_kwargs):
        raise RuntimeError("forge unavailable")

    monkeypatch.setattr(HuntConfigRegistry, "save", refuse)

    resp = client.post("/api/v1/sigma/propagate", headers=admin_headers)

    assert resp.status_code == 200, resp.text
    assert resp.headers["X-DFE-Review-Required"] == "true"
    report = resp.json()["report"]
    assert report["error"] == "forge unavailable"
    assert report["created"] == [_BINDING]
    assert report["pr_urls"] == ["http://forge/pr/1"]


def test_propagate_in_dev_carries_no_review_header(client, app, admin_headers, tmp_path):
    crud = _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)
    _rebind(crud, environment="dev", mode="team")

    resp = client.post("/api/v1/sigma/propagate", headers=admin_headers)

    assert resp.status_code == 200, resp.text
    assert "X-DFE-Review-Required" not in resp.headers
    assert resp.json()["report"]["review_required"] is False


def test_a_hunt_propagated_with_no_customers_reads_no_org(client, app, admin_headers, tmp_path):
    """Not the rows tagged ``default``: it runs nothing until it names a customer."""
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)

    resp = client.post("/api/v1/sigma/propagate", headers=admin_headers)

    assert resp.status_code == 200, resp.text
    hunt = client.get("/api/v1/hunts/sigma_hunt_windows-audit", headers=admin_headers)
    assert hunt.status_code == 200, hunt.text
    assert hunt.json()["customers"] == []
    assert hunt.json()["customer_tenant_ids"] == {}


def test_propagate_refuses_a_customer_naming_no_registered_org(
    client, app, admin_headers, tmp_path
):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    _seed_selected(client, admin_headers, tmp_path)

    resp = client.post(
        "/api/v1/sigma/propagate", json={"hunt_customers": ["ghost"]}, headers=admin_headers
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "unknown_org"
    assert (
        client.get("/api/v1/hunts/sigma_hunt_windows-audit", headers=admin_headers).status_code
        == 404
    )


def test_propagate_no_selection_is_empty_report(client, app, admin_headers, tmp_path):
    _wire_gitcrud(app, tmp_path)
    _add_windows_source()
    resp = client.post("/api/v1/sigma/propagate", headers=admin_headers)
    assert resp.status_code == 200
    report = resp.json()["report"]
    assert report["total_selected"] == 0
    assert report["created"] == []


def test_a_run_makes_hunts_only_over_orgs_the_caller_may_read(app, client, api_settings, tmp_path):
    _wire_gitcrud(app, tmp_path)
    define_role(app, "org_sigma", ["sigma:*"], scoped=True)
    held = caller_in_group(app, api_settings, "sigma", roles=["org_sigma"], org_ids=["org_a"])

    refused = held.post("/api/v1/sigma/propagate", json={"hunt_customers": ["org_b"]})

    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "org_not_granted"
    allowed = held.post("/api/v1/sigma/propagate", json={"hunt_customers": ["org_a"]})
    assert allowed.status_code == 200, allowed.text
