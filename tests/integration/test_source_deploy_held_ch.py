#  Project:      dfe-engine
#  File:         tests/integration/test_source_deploy_held_ch.py
#  Purpose:      A production+team source deploy changes nothing until its review merges
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""A production+team source deploy, held for review, against a real ClickHouse, Kafka and deploy repo.

The deploy sends its record to a review branch and changes no table, topic or app.
Merging the branch puts the version on main, and the next merged-deploy pass runs
the deploy an unheld one runs, committing the app overlays it compiles to main with
no second review. A branch closed unmerged never reaches main, so its table stays
as it was. Merging and closing are done on the local deploy repo, as a forge does on
the remote.

A deploy held or not finishes only once its table's access rules are in place.
"""

import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from clickhouse_connect.driver.httpclient import HttpClient
from confluent_kafka.admin import AdminClient
from dulwich import porcelain
from dulwich.repo import Repo

from dfe_engine.api.v1.sources import converge_merged_deploys
from dfe_engine.appmgmt import derived, instances
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.governance.ch.bootstrap import TENANT_ISOLATION_ENV
from dfe_engine.governance.ch.models import tenant_policy_name
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.schema.retention import request_converge
from dfe_engine.source.deployment import SourceDeploymentStore
from tests.support.engine_stack import converged

pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]

REVIEW_PREFIX = b"refs/heads/dfe/"
LOADER = "dfe-loader"
GIT_IDENTITY = b"reviewer <reviewer@example.com>"


@pytest.fixture(autouse=True)
def _access_rules_on(monkeypatch):
    """Every deploy here keeps access rules unless its test turns them off."""
    monkeypatch.delenv(TENANT_ISOLATION_ENV, raising=False)


@pytest.fixture
def source_name(kafka_bootstrap):
    """Make a source name, and delete its topics once the engine has stopped.

    Name it ahead of the engine's fixture, which pytest then tears down first.
    """
    names: list[str] = []

    def named(prefix: str) -> str:
        names.append(f"{prefix}-{uuid.uuid4().hex[:8]}")
        return names[-1]

    yield named
    own = tuple(f"{name}_" for name in names)
    if doomed := [topic for topic in _topics(kafka_bootstrap) if topic.startswith(own)]:
        admin = AdminClient({"bootstrap.servers": kafka_bootstrap})
        for deleted in admin.delete_topics(doomed).values():
            deleted.result(10)


class _RecordingForge:
    """Opens each review PR as a forge would, recording its branch."""

    def __init__(self) -> None:
        self.heads: list[str] = []

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        self.heads.append(head)
        return PullRequest(number=len(self.heads), url=f"http://forge/pr/{head}", branch=head)


def _body(name: str, header: dict) -> dict:
    return {
        "display_name": name,
        "enabled": True,
        "header": header,
        "match": {"field": "tags.collector.type", "value": name},
        "schema": {"meta_schema": "meta/syslog"},
        "source": name,
    }


def _review_branches(stack: SimpleNamespace) -> list[bytes]:
    with Repo(str(stack.crud.repo.path)) as repo:
        return sorted(ref for ref in repo.refs.allkeys() if ref.startswith(REVIEW_PREFIX))


def _merge_reviews(stack: SimpleNamespace) -> None:
    """Merge every open review branch into main and delete it, as the forge does on merge."""
    repo = stack.crud.repo
    with repo._write_lock, repo._lock:
        for ref in _review_branches(stack):
            branch = ref.removeprefix(b"refs/heads/")
            porcelain.merge(str(repo.path), branch, author=GIT_IDENTITY, committer=GIT_IDENTITY)
            porcelain.branch_delete(str(repo.path), branch)


def _close_reviews(stack: SimpleNamespace) -> None:
    """Delete every open review branch unmerged, as a forge does on a closed PR."""
    repo = stack.crud.repo
    with repo._write_lock, repo._lock:
        for ref in _review_branches(stack):
            porcelain.branch_delete(str(repo.path), ref.removeprefix(b"refs/heads/"))


def _following(stack: SimpleNamespace, review: str) -> list[str]:
    """The subject of every commit on main that names *review* in its ``DFE-Follows-Review`` trailer."""
    trailer = f"DFE-Follows-Review: {review}"
    with Repo(str(stack.crud.repo.path)) as repo:
        messages = [entry.commit.message.decode() for entry in repo.get_walker()]
    return [m.splitlines()[0] for m in messages if trailer in m.splitlines()]


def _merged_pass(stack: SimpleNamespace) -> None:
    trigger = stack.app.state.merged_deploy_converge
    trigger.request()
    assert trigger.wait_idle(120.0), "the merged-deploy pass was still running after 120 s"


def _columns(ch_client, database: str, table: str) -> set[str]:
    rows = ch_client.query(
        "SELECT name FROM system.columns WHERE database = {db:String} AND table = {t:String}",
        parameters={"db": database, "t": table},
    ).result_rows
    return {str(row[0]) for row in rows}


def _ddl(text: str) -> list[str]:
    """A CREATE TABLE without the line stamping when it was generated."""
    return [line for line in text.splitlines() if not line.startswith("-- Generated at:")]


def _topics(bootstrap: str) -> set[str]:
    return set(AdminClient({"bootstrap.servers": bootstrap}).list_topics(timeout=10).topics)


def _store(stack: SimpleNamespace) -> SourceDeploymentStore:
    return SourceDeploymentStore.from_settings(stack.app.state.settings)


def _apps_plan(stack: SimpleNamespace) -> list[str]:
    """What the apps still need to match the sources on main. Empty is in step."""
    from dfe_engine.api.deps import get_source_registry

    state = stack.app.state
    changes = derived.plan(
        stack.crud,
        get_source_registry(),
        state.settings,
        tenancy=Tenancy.read(state.org_registry),
    )
    return [change.describe() for change in changes]


def _run_loader(stack: SimpleNamespace) -> instances.AppInstance:
    """Deploy a loader whose routing is in step with main, as an operator's merged PR leaves it."""
    loader = instances.instance_of(LOADER, "default")
    stack.crud.put(
        instances.HELMVARS_CLASS, loader.overlay_name, instances.initial_overlay(loader), "test"
    )
    state = stack.app.state
    from dfe_engine.api.deps import get_source_registry

    # The app's timed passes write to the same deploy repo.
    stack.crud.retry_on_conflict(
        lambda: derived.reconcile(
            stack.crud,
            get_source_registry(),
            state.settings,
            tenancy=Tenancy.read(state.org_registry),
        )
    )
    assert _apps_plan(stack) == []
    return loader


def _create(stack: SimpleNamespace, name: str, header: dict) -> None:
    created = stack.client.post("/api/v1/sources", headers=stack.headers, json=_body(name, header))
    assert created.status_code == 202, created.text
    _merge_reviews(stack)


def _deploy(stack: SimpleNamespace, name: str) -> dict:
    resp = stack.client.post(f"/api/v1/sources/{name}/deploy", headers=stack.headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _assert_held(stack: SimpleNamespace, body: dict, name: str, applied_version: str | None):
    """The deploy went to review, and this engine records it unapplied."""
    assert body["review_required"] is True
    assert body["review_branch"]
    assert body["applied"] is False
    assert body["statements_applied"] == 0
    assert body["topics_ensured"] == []
    doc = _store(stack).load_deploy_document(name)
    assert doc is not None
    assert doc.versions[body["version"]].applied is False
    assert doc.deployed_version == applied_version


def test_a_held_deploy_changes_nothing_until_its_review_merges(
    ch_client, source_name, held_kafka_stack, kafka_bootstrap
):
    stack = held_kafka_stack
    forge = _RecordingForge()
    stack.app.state.forge = forge
    name = source_name("held")
    _create(stack, name, {"type": "timeseries", "version": "1.0.0"})
    loader = _run_loader(stack)

    body = _deploy(stack, name)

    _assert_held(stack, body, name, applied_version=None)
    _merged_pass(stack)
    assert _columns(ch_client, stack.database, name) == set()
    assert f"{name}_land" not in _topics(kafka_bootstrap)

    _merge_reviews(stack)
    assert _apps_plan(stack), "main records the deploy, so the apps are behind it"
    _merged_pass(stack)

    # The pass ran the deploy an unheld one runs: table, topics, apps, then the record.
    doc = _store(stack).load_deploy_document(name)
    assert doc is not None
    assert doc.deployed_version == body["version"]
    record = doc.versions[body["version"]]
    assert record.applied is True
    assert _ddl(record.create_table) == _ddl(body["create_table"])
    assert _columns(ch_client, stack.database, name)
    assert f"{name}_land" in _topics(kafka_bootstrap)
    assert f"{name}_land" in record.topics_ensured
    # The apps follow the merged review to main: nothing left to do, and no second review.
    assert _apps_plan(stack) == []
    assert name in str(instances.read_overlay(stack.crud, loader))
    assert _review_branches(stack) == []
    assert forge.heads == []
    assert _following(stack, f"sources/{name}@{body['version']}")
    # Applied once: the next pass finds nothing to deploy.
    statements = record.statements_applied
    _merged_pass(stack)
    again = _store(stack).load_deploy(name, body["version"])
    assert again is not None
    assert again.statements_applied == statements


def test_a_review_closed_unmerged_leaves_the_table_untouched(
    ch_client, source_name, held_kafka_stack
):
    stack = held_kafka_stack
    stack.app.state.forge = _RecordingForge()
    name = source_name("closed")
    _create(stack, name, {"type": "minimal", "version": "1.0.0"})
    first = _deploy(stack, name)
    _merge_reviews(stack)
    _merged_pass(stack)
    before = _columns(ch_client, stack.database, name)
    assert before

    # A header with more columns is a new major version.
    updated = stack.client.put(
        f"/api/v1/sources/{name}",
        headers=stack.headers,
        json=_body(name, {"type": "timeseries", "version": "1.0.0"}),
    )
    assert updated.status_code == 200, updated.text
    _merge_reviews(stack)
    second = _deploy(stack, name)
    assert second["version"] != first["version"]
    assert second["columns_added"], "the held version adds columns the live table lacks"
    _assert_held(stack, second, name, applied_version=first["version"])

    # Neither pass takes the version main does not record: the default-TTL pass reads this engine's applied version.
    request_converge(stack.app.state)
    converged(stack)
    _merged_pass(stack)
    assert _columns(ch_client, stack.database, name) == before

    _close_reviews(stack)
    _merged_pass(stack)
    request_converge(stack.app.state)
    converged(stack)

    assert _columns(ch_client, stack.database, name) == before
    doc = _store(stack).load_deploy_document(name)
    assert doc is not None
    assert doc.deployed_version == first["version"]
    assert doc.versions[second["version"]].applied is False


@contextmanager
def _rules_refused(table: str):
    """A ClickHouse that refuses each access rule on *table* and takes every other statement."""
    run = HttpClient.command

    def refusing(self, cmd, *args, **kwargs):
        if "ROW POLICY" in str(cmd) and f"`{table}`" in str(cmd):
            raise DatabaseError("Code: 497. DB::Exception: refused")
        return run(self, cmd, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(HttpClient, "command", refusing)
        yield


def _has_rules(ch_client, database: str, table: str) -> bool:
    """Whether the table's access rule is in place."""
    rows = ch_client.query(
        "SELECT count() FROM system.row_policies "
        "WHERE database = {db:String} AND table = {t:String} AND short_name = {name:String}",
        parameters={"db": database, "t": table, "name": tenant_policy_name(database, table)},
    ).result_rows
    return rows[0][0] == 1


def _assert_unfinished(ch_client, stack, name: str, bootstrap: str) -> None:
    """Neither the table nor anything else of the deploy is there."""
    assert not _columns(ch_client, stack.database, name)
    doc = _store(stack).load_deploy_document(name)
    assert doc is None or doc.deployed_version is None
    assert f"{name}_land" not in _topics(bootstrap)


def _assert_finished(ch_client, stack, name: str, version: str, loader, bootstrap: str) -> None:
    assert _has_rules(ch_client, stack.database, name)
    doc = _store(stack).load_deploy_document(name)
    assert doc is not None
    assert (doc.deployed_version, doc.versions[version].applied) == (version, True)
    assert f"{name}_land" in _topics(bootstrap)
    assert name in str(instances.read_overlay(stack.crud, loader))


def test_a_merged_deploy_waits_for_its_access_rules(
    ch_client, source_name, held_kafka_stack, kafka_bootstrap
):
    stack = held_kafka_stack
    stack.app.state.forge = _RecordingForge()
    name = source_name("rules")
    _create(stack, name, {"type": "timeseries", "version": "1.0.0"})
    loader = _run_loader(stack)
    version = _deploy(stack, name)["version"]
    _merge_reviews(stack)

    with _rules_refused(name):
        outcome = stack.client.portal.call(converge_merged_deploys, stack.app)
        assert outcome.deployed == []
        assert [error.partition(":")[0] for error in outcome.errors] == [f"{name}@{version}"]
        _assert_unfinished(ch_client, stack, name, kafka_bootstrap)

    outcome = stack.client.portal.call(converge_merged_deploys, stack.app)

    # The app's timed pass may take the deploy first, which leaves this call nothing to run.
    assert outcome.errors == []
    _assert_finished(ch_client, stack, name, version, loader, kafka_bootstrap)


@pytest.mark.parametrize("gains_a_table", [False, True], ids=["new", "gains-a-table"])
def test_a_direct_deploy_waits_for_its_access_rules(
    ch_client, source_name, kafka_stack, kafka_bootstrap, gains_a_table
):
    stack = kafka_stack
    name = source_name("rules")
    body = _body(name, {"type": "timeseries", "version": "1.0.0"})
    first = {key: value for key, value in body.items() if not (gains_a_table and key == "schema")}
    created = stack.client.post("/api/v1/sources", headers=stack.headers, json=first)
    assert created.status_code == 201, created.text
    loader = _run_loader(stack)
    if gains_a_table:
        updated = stack.client.put(f"/api/v1/sources/{name}", headers=stack.headers, json=body)
        assert updated.status_code == 200, updated.text

    with _rules_refused(name):
        resp = stack.client.post(f"/api/v1/sources/{name}/deploy", headers=stack.headers)
        assert (resp.status_code, resp.json()["code"]) == (502, "access_rules_not_applied")
        _assert_unfinished(ch_client, stack, name, kafka_bootstrap)

    version = _deploy(stack, name)["version"]

    _assert_finished(ch_client, stack, name, version, loader, kafka_bootstrap)


def test_a_deployment_that_keeps_no_access_rules_deploys_without_them(
    source_name, kafka_stack, monkeypatch
):
    monkeypatch.setenv(TENANT_ISOLATION_ENV, "false")
    name = source_name("rules")
    created = kafka_stack.client.post(
        "/api/v1/sources",
        headers=kafka_stack.headers,
        json=_body(name, {"type": "minimal", "version": "1.0.0"}),
    )
    assert created.status_code == 201, created.text

    with _rules_refused(name):
        assert _deploy(kafka_stack, name)["applied"] is True


def test_a_new_version_waits_for_its_access_rules(
    ch_client, source_name, kafka_stack, kafka_bootstrap
):
    stack = kafka_stack
    name = source_name("rules")
    created = stack.client.post(
        "/api/v1/sources",
        headers=stack.headers,
        json=_body(name, {"type": "minimal", "version": "1.0.0"}),
    )
    assert created.status_code == 201, created.text
    loader = _run_loader(stack)
    first = _deploy(stack, name)["version"]
    updated = stack.client.put(
        f"/api/v1/sources/{name}",
        headers=stack.headers,
        json=_body(name, {"type": "timeseries", "version": "1.0.0"}),
    )
    assert updated.status_code == 200, updated.text

    with _rules_refused(name):
        resp = stack.client.post(f"/api/v1/sources/{name}/deploy", headers=stack.headers)
        assert (resp.status_code, resp.json()["code"]) == (502, "access_rules_not_applied")
    doc = _store(stack).load_deploy_document(name)
    assert doc is not None
    assert doc.deployed_version == first

    version = _deploy(stack, name)["version"]

    assert version != first
    _assert_finished(ch_client, stack, name, version, loader, kafka_bootstrap)


def test_a_view_is_recorded_once_its_access_rules_land(ch_client, source_name, kafka_stack):
    stack = kafka_stack
    name = source_name("rules")
    body = _body(name, {"type": "timeseries", "version": "1.0.0"})
    body["views"] = [{"standard": "ecs"}]
    created = stack.client.post("/api/v1/sources", headers=stack.headers, json=body)
    assert created.status_code == 201, created.text

    with _rules_refused(f"{name}_ecs"):
        resp = stack.client.post(f"/api/v1/sources/{name}/deploy", headers=stack.headers)
        assert (resp.status_code, resp.json()["code"]) == (502, "access_rules_not_applied")
    doc = _store(stack).load_deploy_document(name)
    assert doc is not None
    assert (doc.deployed_version, doc.live_views) == (None, {"ecs": ""})

    _deploy(stack, name)

    assert _has_rules(ch_client, stack.database, f"{name}_ecs")
    doc = _store(stack).load_deploy_document(name)
    assert doc is not None
    assert list(doc.live_views) == ["ecs"]

    with _rules_refused(f"{name}_ecs"):
        resp = stack.client.post(f"/api/v1/sources/{name}/deploy", headers=stack.headers)
        assert (resp.status_code, resp.json()["code"]) == (502, "access_rules_not_applied")
    doc = _store(stack).load_deploy_document(name)
    assert doc is not None
    assert doc.live_views == {"ecs": ""}
