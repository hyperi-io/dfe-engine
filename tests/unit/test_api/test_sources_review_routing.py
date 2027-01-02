#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_sources_review_routing.py
#  Purpose:      Source and derived-schema writes routed to review say so, and change nothing else
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A production+team source or derived-schema write answers "awaiting review", not "saved".

The source routes answer with a status body, so it carries ``review_required`` and
``pr_url`` as an app-overlay save's ``WriteResult`` does. The derived-schema routes
answer with the resource or a 204, so they use the review headers the hunt routes
use. A delete held for review leaves the source's topics and records alone.
"""

import pytest

from dfe_engine.api.deps import _registries
from dfe_engine.api.v1 import sources as sources_module
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.schema.derived_registry import DerivedSchemaRegistry
from dfe_engine.schema.registry import SchemaRegistry
from dfe_engine.source.core_sources import seed_core_sources
from dfe_engine.source.registry import SourceRegistry
from dfe_engine.yaml_utils import yaml_dump
from tests.support.held_callers import caller_in_group, define_role
from tests.support.threads import wait_until

SOURCES = "/api/v1/sources"

_SOURCE = {
    "source": "fw-logs",
    "description": "firewall logs",
    "match": {"field": "tags.collector.type", "value": "fw-logs"},
}


class _RecordingForge:
    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        return PullRequest(number=7, url="http://forge/pr/7", branch=head)


@pytest.fixture
def deploy_repo(client, tmp_path):
    """A real local deploy repo with one commit on main.

    ``client`` comes first, so these registries replace the ones the lifespan built.
    """
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    crud = GitCrud(repo, default_registry())
    crud.put("sources", "seed", {"source": "seed"}, "seed")
    # An engine with a deploy repo has no delete-only pass, which would read these registries.
    client.app.state.source_delete_retry.close(10)
    return crud


def _rebind(crud, *, environment: str, mode: str, forge=None) -> None:
    posture = WritePosture(environment=environment, mode=mode, forge=forge)
    schemas_tree = _registries["meta_schema"]._directory
    for key, registry in (
        ("source", SourceRegistry(crud=crud, posture=posture)),
        ("derived_schema", DerivedSchemaRegistry(crud=crud, posture=posture)),
        (
            "meta_schema",
            SchemaRegistry(schemas_tree, refresh_interval=0, crud=crud, posture=posture),
        ),
    ):
        previous = _registries.get(key)
        close = getattr(previous, "close", None)
        if close is not None:
            close()
        _registries[key] = registry


def _on_main(crud, name: str) -> bool:
    return (crud.repo_path / "config" / "sources" / f"{name}.yaml").is_file()


def _create(client, headers):
    return client.post(SOURCES, json=_SOURCE, headers=headers)


def test_a_dev_create_is_saved_and_says_so(client, admin_headers, deploy_repo):
    _rebind(deploy_repo, environment="dev", mode="team")

    resp = _create(client, admin_headers)

    assert resp.status_code == 201, resp.text
    assert resp.json()["review_required"] is False
    assert "X-DFE-Review-Required" not in resp.headers
    assert _on_main(deploy_repo, "fw-logs")


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"source: [x\n", id="bad-yaml"),
        pytest.param(b"- a\n", id="list"),
        pytest.param(b"[]\n", id="empty-list"),
        pytest.param(b"description: \xff\xfe\n", id="not-utf8"),
        pytest.param(b"since: 2026-13-45\n", id="impossible-date"),
        pytest.param(b"since: !!int x\n", id="bad-int-tag"),
    ],
)
def test_a_source_file_that_is_not_a_mapping_is_named_and_blocks_no_other(
    client, admin_headers, deploy_repo, content
):
    _rebind(deploy_repo, environment="dev", mode="team")
    broken = deploy_repo.repo_path / "config" / "sources" / "broken.yaml"
    broken.write_bytes(content)

    assert _create(client, admin_headers).status_code == 201
    patched = client.patch(f"{SOURCES}/fw-logs", json={"enabled": False}, headers=admin_headers)
    assert patched.status_code == 200, patched.text
    listed = client.get(SOURCES, headers=admin_headers)
    assert listed.status_code == 200, listed.text
    assert "fw-logs" in listed.text
    assert "broken" not in listed.text

    for method in ("GET", "DELETE"):
        resp = client.request(method, f"{SOURCES}/broken", headers=admin_headers)
        assert resp.status_code == 409, resp.text
        assert "stored source 'broken' can't be read: the file is not a YAML" in resp.text
    bulk = {"action": "disable", "sources": ["broken"]}
    failed = client.post(f"{SOURCES}/bulk", json=bulk, headers=admin_headers).json()["failed"]
    assert [entry["code"] for entry in failed] == ["conflict"]
    assert broken.exists()


_FETCHER_SOURCE = (
    "source: {name}\ncurrent: 1.0.0\nversions:\n  1.0.0:\n    date_time: '2026-01-01'\n"
    "    fetcher: {{source_type: {kind}, org: org_a, config: {{}}}}\n"
)


@pytest.mark.parametrize("kind", ["aws", "secretive-type"], ids=["readable", "unreadable"])
@pytest.mark.parametrize(
    ("method", "route", "body"),
    [
        pytest.param("GET", "json-paths", None, id="json-paths"),
        pytest.param("GET", "sample-rows", None, id="sample-rows"),
        pytest.param("POST", "promote-field", {"json_path": "a.b"}, id="promote-field"),
    ],
)
def test_another_orgs_source_is_fenced_from_its_schema_routes(
    app, api_settings, deploy_repo, customer_orgs, method, route, body, kind
):
    _rebind(deploy_repo, environment="dev", mode="team")
    stored = deploy_repo.repo_path / "config" / "sources" / "theirs.yaml"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_text(_FETCHER_SOURCE.format(name="theirs", kind=kind), encoding="utf-8")
    define_role(app, "schema_editor", ["schema:read", "schema:write"], scoped=True)
    caller = caller_in_group(
        app, api_settings, "schema-org-b", roles=["schema_editor"], org_ids=["org_b"]
    )

    resp = caller.request(method, f"/api/v1/schemas/theirs/{route}", json=body)

    assert resp.status_code == 403, resp.text
    assert kind not in resp.text


def test_a_damaged_file_does_not_stop_core_source_seeding(client, api_settings, deploy_repo):
    _rebind(deploy_repo, environment="dev", mode="team")
    registry = _registries["source"]
    seed_core_sources(registry, api_settings, tables_bootstrapped=True)
    (deploy_repo.repo_path / "config" / "sources" / "broken.yaml").write_text("- a\n", "utf-8")

    assert seed_core_sources(registry, api_settings, tables_bootstrapped=True) == []


@pytest.mark.parametrize("write", ["create", "update", "enable"])
def test_the_same_change_sent_again_answers_with_its_open_review(
    client, admin_headers, deploy_repo, write
):
    if write != "create":
        _rebind(deploy_repo, environment="dev", mode="team")
        assert _create(client, admin_headers).status_code == 201
    _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())

    def send() -> str:
        if write == "create":
            answer = _create(client, admin_headers)
        elif write == "update":
            changed = {**_SOURCE, "description": "changed"}
            answer = client.put(f"{SOURCES}/fw-logs", json=changed, headers=admin_headers)
        else:
            url = f"{SOURCES}/fw-logs"
            answer = client.patch(url, json={"enabled": False}, headers=admin_headers)
        return answer.json()["review_branch"]

    assert send() == send()


@pytest.mark.parametrize("forge", [True, False], ids=["forge", "no-forge"])
@pytest.mark.parametrize("write", ["create", "update", "enable"])
def test_a_production_team_save_answers_awaiting_review(
    client, admin_headers, deploy_repo, monkeypatch, write, forge
):
    if write != "create":
        _rebind(deploy_repo, environment="dev", mode="team")
        assert _create(client, admin_headers).status_code == 201
    _rebind(
        deploy_repo,
        environment="production",
        mode="team",
        forge=_RecordingForge() if forge else None,
    )
    reconciled: list[str] = []
    real = sources_module.reconcile_derived_apps

    def recording(*args, **kwargs):
        reconciled.append("reconcile")
        return real(*args, **kwargs)

    monkeypatch.setattr(sources_module, "reconcile_derived_apps", recording)
    if write == "create":
        resp = _create(client, admin_headers)
    elif write == "update":
        resp = client.put(
            f"{SOURCES}/fw-logs", json={**_SOURCE, "description": "changed"}, headers=admin_headers
        )
    else:
        resp = client.patch(f"{SOURCES}/fw-logs", json={"enabled": False}, headers=admin_headers)

    # A create that main does not carry yet is accepted, not created.
    assert resp.status_code == (202 if write == "create" else 200), resp.text
    body = resp.json()
    assert body["review_required"] is True
    assert body["message"] == "awaiting review"
    assert body["review_branch"].startswith("dfe/source/")
    assert resp.headers["X-DFE-Review-Required"] == "true"
    if forge:
        assert body["pr_url"] == "http://forge/pr/7"
        assert resp.headers["X-DFE-PR-Url"] == "http://forge/pr/7"
    else:
        assert body["pr_url"] is None
    # main is unchanged, so there is nothing for the apps to follow yet
    assert reconciled == []
    assert _on_main(deploy_repo, "fw-logs") is (write != "create")


@pytest.mark.parametrize("environment", ["dev", "production"])
def test_an_update_drops_the_draft_build_once_main_holds_it(
    client, admin_headers, deploy_repo, monkeypatch, environment
):
    _rebind(deploy_repo, environment="dev", mode="team")
    assert _create(client, admin_headers).status_code == 201
    _rebind(deploy_repo, environment=environment, mode="team", forge=_RecordingForge())
    dropped: list[str] = []
    monkeypatch.setattr(
        sources_module.SourceDeploymentStore,
        "delete_build",
        lambda self, name, version, *, source=None: dropped.append(name),
    )

    resp = client.put(
        f"{SOURCES}/fw-logs",
        json={**_SOURCE, "views": [{"standard": "cim"}]},
        headers=admin_headers,
    )

    assert resp.status_code == 200, resp.text
    assert dropped == (["fw-logs"] if environment == "dev" else [])


def test_a_delete_held_for_review_keeps_the_topics_and_the_records(
    client, admin_headers, deploy_repo, monkeypatch
):
    _rebind(deploy_repo, environment="dev", mode="team")
    assert _create(client, admin_headers).status_code == 201
    _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
    removed: list[str] = []

    def remove_topics(name, topics, settings):
        removed.append(name)
        return topics, []

    monkeypatch.setattr(sources_module, "_remove_topics_named", remove_topics)
    forgotten: list[str] = []
    monkeypatch.setattr(
        sources_module.SourceDeploymentStore,
        "delete_source_records",
        lambda self, name: forgotten.append(name),
    )

    resp = client.delete(f"{SOURCES}/fw-logs", headers=admin_headers)

    assert resp.status_code == 200, resp.text
    assert resp.json()["review_required"] is True
    assert resp.json()["pr_url"] == "http://forge/pr/7"
    assert resp.headers["X-DFE-Review-Required"] == "true"
    assert removed == []
    assert forgotten == []
    assert _on_main(deploy_repo, "fw-logs")


_DERIVED = {
    "base": "meta/beats/filebeat",
    "base_version": "1.0.0",
    "current": "1.0.0",
    "versions": {
        "1.0.0": {
            "date": "2026-09-21",
            "summary": "system.auth subset",
            "select": [{"name": "timestamp"}],
        }
    },
}


@pytest.fixture
def base_schema(client, admin_headers):
    """The meta schema the derived one selects from."""
    response = client.post(
        f"/api/v1/schemas/definitions/{_DERIVED['base']}",
        headers=admin_headers,
        json={
            "current": "1.0.0",
            "versions": {
                "1.0.0": {
                    "date": "2026-09-21",
                    "type": "model",
                    "summary": "filebeat base",
                    "columns": [{"name": "timestamp", "type": "timestamp", "_field_type": "base"}],
                }
            },
        },
    )
    assert response.status_code == 201, response.text


@pytest.mark.parametrize("write", ["create", "delete"])
def test_a_derived_schema_write_held_for_review_carries_the_review_headers(
    client, admin_headers, deploy_repo, base_schema, write
):
    path = "/api/v1/schemas/definitions/derived/beats/fw_subset"
    if write == "delete":
        _rebind(deploy_repo, environment="dev", mode="team")
        assert client.post(path, json=_DERIVED, headers=admin_headers).status_code == 201
    _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())

    if write == "create":
        resp = client.post(path, json=_DERIVED, headers=admin_headers)
    else:
        resp = client.delete(path, headers=admin_headers)

    assert resp.status_code in (201, 204), resp.text
    assert resp.headers["X-DFE-Review-Required"] == "true"
    assert resp.headers["X-DFE-PR-Url"] == "http://forge/pr/7"


@pytest.mark.parametrize("action", ["delete", "disable"])
def test_a_bulk_write_held_for_review_is_listed_apart_and_left_alone(
    client, admin_headers, deploy_repo, monkeypatch, action
):
    _rebind(deploy_repo, environment="dev", mode="team")
    assert _create(client, admin_headers).status_code == 201
    _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
    removed: list[str] = []

    def remove_topics(name, topics, settings):
        removed.append(name)
        return topics, []

    monkeypatch.setattr(sources_module, "_remove_topics_named", remove_topics)

    resp = client.post(
        f"{SOURCES}/bulk",
        json={"action": action, "sources": [{"source": "fw-logs"}]},
        headers=admin_headers,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["succeeded"] == []
    assert body["awaiting_review"] == ["fw-logs"]
    assert body["review_required"] is True
    assert body["pr_url"] == "http://forge/pr/7"
    assert resp.headers["X-DFE-Review-Required"] == "true"
    assert removed == []
    assert _on_main(deploy_repo, "fw-logs")


@pytest.mark.parametrize(
    ("environment", "dry_run", "held"),
    [("production", False, True), ("production", True, False), ("dev", False, False)],
    ids=["held", "a plan writes nothing", "dev"],
)
def test_a_bulk_deploy_says_which_sources_go_to_review(
    client, admin_headers, deploy_repo, monkeypatch, environment, dry_run, held
):
    _rebind(deploy_repo, environment="dev", mode="team")
    assert _create(client, admin_headers).status_code == 201
    _rebind(deploy_repo, environment=environment, mode="team", forge=_RecordingForge())

    async def ran(*args, task):
        return {}

    monkeypatch.setattr(sources_module, "_run_source_deploy_task", ran)

    resp = client.post(
        f"{SOURCES}/bulk",
        json={"action": "deploy", "dry_run": dry_run, "sources": [{"source": "fw-logs"}]},
        headers=admin_headers,
    )

    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["awaiting_review"] == (["fw-logs"] if held else [])
    assert body["succeeded"] == ([] if held else ["fw-logs"])
    assert body["review_required"] is held
    assert resp.headers.get("X-DFE-Review-Required") == ("true" if held else None)
    assert [task["source"] for task in body["deployments"]] == ["fw-logs"]
    route = f"/api/v1/{body['deployments'][0]['operation']}"
    operation: dict = {}

    def finished() -> bool:
        operation.update(client.get(route, headers=admin_headers).json())
        return operation["done"]

    wait_until(finished)
    assert operation.get("error") is None, operation


def test_a_bulk_deploy_reports_an_illegal_name_beside_the_started_one(
    client, admin_headers, deploy_repo
):
    _rebind(deploy_repo, environment="dev", mode="team")
    assert _create(client, admin_headers).status_code == 201

    resp = client.post(
        f"{SOURCES}/bulk",
        json={"action": "deploy", "dry_run": True, "sources": ["fw-logs", "bad name"]},
        headers=admin_headers,
    )

    assert resp.status_code == 202, resp.text
    assert [task["source"] for task in resp.json()["deployments"]] == ["fw-logs"]
    (failed,) = resp.json()["failed"]
    assert (failed["source"], failed["code"]) == ("bad name", "invalid_name")


def test_a_catalogue_create_held_for_review_is_listed_apart(client, admin_headers, deploy_repo):
    _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())

    resp = client.post(
        f"{SOURCES}/from-catalogue",
        json={"entries": [{"entry": "okta", "intake": "beats"}]},
        headers=admin_headers,
    )

    assert resp.status_code in (200, 201, 202), resp.text
    body = resp.json()
    assert body["created"] == []
    assert len(body["awaiting_review"]) == 1
    assert body["review_required"] is True
    assert resp.headers["X-DFE-Review-Required"] == "true"
    assert not _on_main(deploy_repo, body["awaiting_review"][0])


def test_an_import_held_for_review_says_so_and_leaves_main(client, admin_headers, deploy_repo):
    _rebind(deploy_repo, environment="dev", mode="team")
    assert _create(client, admin_headers).status_code == 201
    exported = client.get(f"{SOURCES}/fw-logs/export", headers=admin_headers)
    assert exported.status_code == 200, exported.text
    assert client.delete(f"{SOURCES}/fw-logs", headers=admin_headers).status_code == 200
    _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())

    resp = client.post(f"{SOURCES}/import", json=exported.json(), headers=admin_headers)

    assert resp.status_code in (200, 201), resp.text
    assert resp.headers["X-DFE-Review-Required"] == "true"
    assert resp.headers["X-DFE-PR-Url"] == "http://forge/pr/7"
    assert not _on_main(deploy_repo, "fw-logs")


def test_a_deploy_record_held_for_review_leaves_the_apps_as_main_has_them(
    client, admin_headers, deploy_repo, monkeypatch
):
    from dfe_engine.auth.models import AuthContext
    from dfe_engine.source.deployment import SchemaDeployResult

    _rebind(deploy_repo, environment="dev", mode="team")
    assert _create(client, admin_headers).status_code == 201
    _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
    registry = _registries["source"]
    source = registry.get_source("fw-logs")
    reconciled: list[str] = []
    monkeypatch.setattr(
        sources_module, "reconcile_derived_apps", lambda *a, **k: reconciled.append("r")
    )

    class _Store:
        def save_deploy(self, result, source, *, deployed=None) -> None:
            return None

    record = sources_module.ReviewRouting()
    apps = sources_module._record_source_deploy(
        _Store(),  # ty: ignore[invalid-argument-type]  # a stand-in carrying only the call this path makes
        SchemaDeployResult(
            source_name="fw-logs",
            version=source.current,
            dry_run=False,
            applied=True,
            create_table="",
        ),
        source,
        "fw-logs",
        source.current,
        AuthContext(user_id="admin"),
        registry,
        None,  # ty: ignore[invalid-argument-type]  # the held path never reads the request
        record,
    )

    assert record.review_required is True
    assert apps.changes == []
    assert reconciled == []
    assert registry.get_source("fw-logs").deployed_version is None


def test_an_ingest_compat_apply_held_for_review_skips_the_apps_and_says_so(
    client, app, admin_headers, deploy_repo, monkeypatch
):
    from dfe_engine.ingest.store import IngestStore

    IngestStore(deploy_repo).seed_core_profiles()
    monkeypatch.setattr(app.state, "gitcrud", deploy_repo, raising=False)
    _rebind(deploy_repo, environment="production", mode="team", forge=_RecordingForge())
    reconciled: list[str] = []
    monkeypatch.setattr(
        "dfe_engine.api.v1.ingest.reconcile_derived_apps",
        lambda *a, **k: reconciled.append("reconcile"),
    )
    etag = client.get("/api/v1/ingest/compat", headers=admin_headers).headers["ETag"]
    before = deploy_repo.head_revision()

    resp = client.put(
        "/api/v1/ingest/compat", json={"profiles": []}, headers={**admin_headers, "If-Match": etag}
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["X-DFE-Review-Required"] == "true"
    assert resp.json()["review_required"] is True
    assert resp.json()["pr_url"] == "http://forge/pr/7"
    assert reconciled == []
    assert deploy_repo.head_revision() == before


_META = "/api/v1/schemas/definitions/meta/acme/events"
_META_VERSION = {
    "date": "2026-11-24",
    "type": "model",
    "summary": "acme events",
    "columns": [
        {"name": "event_id", "type": "string", "expr": "@source: id", "_field_type": "base"}
    ],
}
_META_BODY = {"current": "1.0.0", "versions": {"1.0.0": _META_VERSION}}
_NEW_VERSION = {
    "type": "addition",
    "summary": "more",
    "columns": [
        {"name": "event_id", "type": "string", "expr": "@source: id", "_field_type": "base"},
        {"name": "more", "type": "string", "expr": "@source: more", "_field_type": "base"},
    ],
}
_IMPORT = {"path": "meta/acme/imported", "current": "1.0.0", "versions": {"1.0.0": _META_VERSION}}

_CORE = "/api/v1/schemas/definitions/meta/acme/shipped"

# (request, status, refused). A refused write changes nothing in either posture. A core
# summary change is the core-resource guard's 409, and a core current pointer is the registry's 422.
_META_WRITES = {
    "create": (("POST", f"{_META}-new", _META_BODY), 201, False),
    "add version": (("POST", f"{_META}/versions", _NEW_VERSION), 201, False),
    "update summary": (("PATCH", f"{_META}?version=1.0.0", {"summary": "changed"}), 200, False),
    "delete version": (("DELETE", f"{_META}/versions/1.0.0", None), 204, False),
    "delete": (("DELETE", _META, None), 204, False),
    "import": (("POST", "/api/v1/schemas/import", _IMPORT), 201, False),
    "core current": (("PATCH", _CORE, {"current": "1.0.0"}), 422, True),
    "core summary": (("PATCH", f"{_CORE}?version=1.0.0", {"summary": "changed"}), 409, True),
}


@pytest.mark.parametrize(
    ("environment", "held"), [("production", True), ("dev", False)], ids=["production+team", "dev"]
)
@pytest.mark.parametrize("write", _META_WRITES)
def test_a_meta_schema_write_carries_the_review_headers_where_main_refuses_it(
    client, admin_headers, deploy_repo, write, environment, held
):
    shipped = _registries["meta_schema"]._directory / "meta" / "acme" / "shipped.yaml"
    shipped.parent.mkdir(parents=True, exist_ok=True)
    yaml_dump(
        {"resource_type": "core", "current": "1.0.0", "versions": {"1.0.0": _META_VERSION}}, shipped
    )
    _rebind(deploy_repo, environment="dev", mode="team")
    assert client.post(_META, json=_META_BODY, headers=admin_headers).status_code == 201
    assert (
        client.post(f"{_META}/versions", json=_NEW_VERSION, headers=admin_headers).status_code
        == 201
    )
    _rebind(deploy_repo, environment=environment, mode="team", forge=_RecordingForge())
    (method, url, body), status_code, refused = _META_WRITES[write]
    reviewed = held and not refused
    before = deploy_repo.head_revision()

    resp = client.request(method, url, json=body, headers=admin_headers)

    assert resp.status_code == status_code, resp.text
    assert (resp.headers.get("X-DFE-Review-Required") == "true") is reviewed
    assert (resp.headers.get("X-DFE-PR-Url") == "http://forge/pr/7") is reviewed
    assert (deploy_repo.head_revision() == before) is (held or refused)
