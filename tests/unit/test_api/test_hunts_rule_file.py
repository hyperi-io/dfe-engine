#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_hunts_rule_file.py
#  Purpose:      A hunt write checks the rule file the hunt runner reads
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A hunt write checks each named rule as the ``{name}.yaml`` the runner reads.

The rule registry writes ``{name}.yaml`` and the runner's rule compiler reads the
same file, so that is the file a hunt write looks for: in ``hunts.rules_dir``, or
in the deploy repo's ``config/rules`` once the registry is backed by it. A rule
not there is refused with 422 ``unknown_rule``, as is a file the runner could not
read as a YAML mapping. A hunt whose rule is deleted afterwards stays editable and
reads back with ``missing_rules`` and an ``error``.
"""

from pathlib import Path

import pytest

from dfe_engine.api.deps import _registries, get_hunt_config_registry, get_rule_registry
from dfe_engine.api.v1 import hunts
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.hunts.deploy_repo import DeployRepoStore
from dfe_engine.hunts.hunt_config_registry import UNREAD_HUNT, HuntConfigRegistry
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleRegistry
from dfe_engine.hunts.run_status import RunStatus

pytestmark = pytest.mark.usefixtures("customer_orgs")

_HUNT = {
    "display_name": "Certutil Abuse",
    "cron": "*/5 * * * *",
    "customers": ["org_a"],
    "global_source_table_name": "dfe.main",
    "global_target_table_name": "dfe.detection",
}

_RULE = {
    "name": "certutil",
    "display_name": "Certutil Abuse",
    "severity": "high",
    "description": "Looks for certutil",
    "source": "main",
    "where_clause": "severity = 'high'",
}

MISSING = "Rule file not found"


def _create_hunt(client, headers, rule: str):
    return client.post(
        "/api/v1/hunts", json={"name": "windows_hunt", **_HUNT, "rules": [rule]}, headers=headers
    )


def _missing_warnings(events: list[dict]) -> list[str]:
    return [event["event"] for event in events if MISSING in event["event"]]


def test_a_hunt_naming_a_stored_rule_finds_its_yaml(
    client, admin_headers, api_settings, audit_events
):
    assert client.post("/api/v1/rules", json=_RULE, headers=admin_headers).status_code == 201
    assert (Path(api_settings.hunts.rules_dir) / "certutil.yaml").is_file()

    resp = _create_hunt(client, admin_headers, "certutil")

    assert resp.status_code == 201, resp.text
    assert _missing_warnings(audit_events) == []


def test_hunt_detail_rules_include_what_the_stored_rule_says(client, admin_headers):
    created = client.post(
        "/api/v1/rules-v2",
        json={
            "name": "certutil",
            "display_name": "Certutil Abuse",
            "description": "Looks for certutil",
            "severity": "high",
            "where_clause": "severity = 'high'",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    assert _create_hunt(client, admin_headers, "certutil").status_code == 201

    detail = client.get("/api/v1/hunts/windows_hunt", headers=admin_headers).json()

    [rule] = detail["rules"]
    assert rule["rule_name"] == "certutil"
    assert rule["display_name"] == "Certutil Abuse"
    assert rule["severity"] == "high"
    assert rule["description"] == "Looks for certutil"


def test_a_hunt_naming_a_missing_rule_is_refused_by_name(client, admin_headers, api_settings):
    resp = _create_hunt(client, admin_headers, "absent")

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "unknown_rule"
    assert "'absent'" in resp.json()["detail"]
    assert not (Path(api_settings.hunts.hunt_dir) / "windows_hunt.yaml").exists()


def test_every_missing_rule_is_named(client, admin_headers):
    assert client.post("/api/v1/rules", json=_RULE, headers=admin_headers).status_code == 201

    resp = client.post(
        "/api/v1/hunts",
        json={"name": "windows_hunt", **_HUNT, "rules": ["certutil", "gone_a", "gone_b"]},
        headers=admin_headers,
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "Not a stored rule: 'gone_a', 'gone_b'"


def _hunt_with_its_rule_deleted(client, headers, api_settings) -> None:
    assert client.post("/api/v1/rules", json=_RULE, headers=headers).status_code == 201
    assert _create_hunt(client, headers, "certutil").status_code == 201
    (Path(api_settings.hunts.rules_dir) / "certutil.yaml").unlink()


def test_a_hunt_shows_an_error_once_its_rule_is_deleted(client, admin_headers, api_settings):
    assert client.post("/api/v1/rules", json=_RULE, headers=admin_headers).status_code == 201
    created = _create_hunt(client, admin_headers, "certutil")
    assert (created.json()["missing_rules"], created.json()["error"]) == ([], "")
    [healthy] = client.get("/api/v1/hunts", headers=admin_headers).json()["items"]
    assert (healthy["missing_rules"], healthy["error"]) == ([], "")

    (Path(api_settings.hunts.rules_dir) / "certutil.yaml").unlink()

    detail = client.get("/api/v1/hunts/windows_hunt", headers=admin_headers).json()
    [rule] = detail["rules"]
    assert (rule["display_name"], rule["severity"], rule["description"]) == (None, None, None)
    [listed] = client.get("/api/v1/hunts", headers=admin_headers).json()["items"]
    for shown in (detail, listed):
        assert shown["missing_rules"] == ["certutil"]
        assert "'certutil'" in shown["error"]


@pytest.mark.parametrize("field", ["display_name", "severity", "description"])
def test_a_rule_s_own_fields_written_on_the_hunt_are_not_shown(client, admin_headers, field):
    for name, written in (("numbered", 3), ("worded", "by hand")):
        get_hunt_config_registry().save(
            name, {**_HUNT, "rules": [{"rule_name": "gone", field: written}]}
        )

        resp = client.get(f"/api/v1/hunts/{name}", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["rules"][0][field] is None


def test_a_hunt_with_org_lists_fires_without_a_rule_whose_file_is_gone(client, admin_headers):
    get_hunt_config_registry().save(
        "windows_hunt",
        {
            "cron": "*/5 * * * *",
            "customers": ["acme"],
            "org_lists": {"a": ["acme"]},
            "rules": [{"rule_name": "gone", "orgs": "a"}],
        },
    )

    detail = client.get("/api/v1/hunts/windows_hunt", headers=admin_headers).json()
    [listed] = client.get("/api/v1/hunts", headers=admin_headers).json()["items"]

    for shown in (detail, listed):
        assert (shown["missing_rules"], shown["error"]) == (["gone"], "")


@pytest.mark.parametrize("file", [None, "where_clause: [unclosed"], ids=["gone", "unreadable"])
def test_a_hunt_that_fires_without_a_rule_isnt_said_to_be_stopped(
    client, admin_headers, api_settings, file
):
    """A rule that came from Sigma runs whatever becomes of the others."""
    directory = Path(api_settings.hunts.rules_dir)
    for name in ("certutil", "from_sigma"):
        rule = Rule(rule_id=name, name=name, where_clause="a = 1", origin={"author": "A"})
        get_rule_registry().save(rule)
    created = client.post(
        "/api/v1/hunts",
        json={"name": "windows_hunt", **_HUNT, "rules": ["certutil", "from_sigma"]},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    (directory / "certutil.yaml").unlink()
    if file:
        (directory / "certutil.yaml").write_text(file, encoding="utf-8")

    detail = client.get("/api/v1/hunts/windows_hunt", headers=admin_headers)
    [listed] = client.get("/api/v1/hunts", headers=admin_headers).json()["items"]

    assert detail.status_code == 200, detail.text
    for shown in (detail.json(), listed):
        assert (shown["missing_rules"], shown["error"]) == ([] if file else ["certutil"], "")


def test_a_hunt_shows_why_its_newest_fire_failed(client, admin_headers, monkeypatch):
    assert client.post("/api/v1/rules", json=_RULE, headers=admin_headers).status_code == 201
    assert _create_hunt(client, admin_headers, "certutil").status_code == 201
    run = RunStatus(hunt_id="windows_hunt", error="refused rule certutil")
    monkeypatch.setattr(hunts, "_run_status_for", lambda *_args: {"windows_hunt": run})

    detail = client.get("/api/v1/hunts/windows_hunt", headers=admin_headers).json()
    [listed] = client.get("/api/v1/hunts", headers=admin_headers).json()["items"]

    assert (detail["error"], listed["error"]) == ("refused rule certutil",) * 2


def test_a_hunt_whose_rule_is_gone_can_still_be_edited_and_disabled(
    client, admin_headers, api_settings
):
    _hunt_with_its_rule_deleted(client, admin_headers, api_settings)

    resp = client.put(
        "/api/v1/hunts/windows_hunt",
        json={**_HUNT, "rules": ["certutil"], "enabled": False},
        headers=admin_headers,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["enabled"] is False
    assert resp.json()["missing_rules"] == ["certutil"]


def test_an_update_cannot_name_a_rule_that_was_never_stored(client, admin_headers, api_settings):
    _hunt_with_its_rule_deleted(client, admin_headers, api_settings)

    resp = client.put(
        "/api/v1/hunts/windows_hunt",
        json={**_HUNT, "rules": ["certutil", "absent"]},
        headers=admin_headers,
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "Not a stored rule: 'absent'"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("- a list\n- not a mapping\n", id="not-a-mapping"),
        pytest.param("where_clause: [unclosed\n", id="not-yaml"),
    ],
)
def test_a_rule_file_the_runner_cannot_read_is_refused(
    client, admin_headers, api_settings, content
):
    (Path(api_settings.hunts.rules_dir) / "broken.yaml").write_text(content, encoding="utf-8")

    resp = _create_hunt(client, admin_headers, "broken")

    assert resp.status_code == 422, resp.text
    assert "broken.yaml" in resp.json()["detail"]


def test_under_gitops_the_hunt_checks_the_deploy_repos_rules(
    client, admin_headers, tmp_path, audit_events
):
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    crud = GitCrud(repo, default_registry())
    store = DeployRepoStore(crud, "rules", environment="dev", mode="team")
    _registries.pop("rules").close()
    _registries["rules"] = RuleRegistry(deploy_repo=store)
    assert client.post("/api/v1/rules", json=_RULE, headers=admin_headers).status_code == 201
    assert (crud.repo_path / "config" / "rules" / "certutil.yaml").is_file()

    resp = _create_hunt(client, admin_headers, "certutil")

    assert resp.status_code == 201, resp.text
    assert _missing_warnings(audit_events) == []


@pytest.mark.parametrize(
    "stored", ["rules: [", "- certutil", "a: &a [*a]"], ids=["not yaml", "a list", "a loop"]
)
def test_one_hunt_that_does_not_read_leaves_the_rest_listed(
    client, admin_headers, tmp_path, stored
):
    crud = GitCrud(GitopsRepo(local_path=str(tmp_path / "deploy"), push=False))
    registry = HuntConfigRegistry(
        deploy_repo=DeployRepoStore(crud, "hunts", environment="dev", mode="team")
    )
    _registries.pop("hunt_configs").close()
    _registries["hunt_configs"] = registry
    registry.save("windows_hunt", {**_HUNT, "rules": []})
    broken_file = crud.repo_path / "config" / "hunts" / "broken.yaml"
    broken_file.write_text(stored, encoding="utf-8")

    resp = client.get("/api/v1/hunts", headers=admin_headers)
    status = client.get("/api/v1/hunts/status", headers=admin_headers)

    assert resp.status_code == 200, resp.text
    broken, read = resp.json()["items"]
    assert (broken["name"], broken["error"]) == ("broken", UNREAD_HUNT)
    assert (read["name"], read["error"]) == ("windows_hunt", "")
    assert status.json()["hunt_count"] == 2
