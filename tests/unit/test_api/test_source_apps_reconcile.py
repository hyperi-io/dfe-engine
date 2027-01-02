#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_source_apps_reconcile.py
#  Purpose:      Tests that a source write brings the deployed apps into step
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Every source write ends by reconciling the deploy repo with the sources.

The regression these guard: a source deployed with a match rule that the
receiver never received, because nothing pushed the compiled routing into the
overlay Argo applies.
"""

import asyncio
import copy
import functools
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from dulwich.objects import ObjectID
from dulwich.repo import Repo
from fastapi import Request

from dfe_engine.api.v1 import sources
from dfe_engine.appmgmt.contract import RefusedConfigError
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitcrud.forge import PullRequest
from dfe_engine.gitcrud.routing import MergedReview, ReviewRouting
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.governance import PolicyStore
from dfe_engine.source.deployment import SourceDeploymentStore
from dfe_engine.yaml_utils import yaml_load
from tests.support.deployed_source import mark_deployed
from tests.support.held_callers import caller_in_group, define_role
from tests.support.threads import queued_for_turn
from tests.unit.test_hyperdx.fake_hyperdx import FakeHyperDX

RECEIVER_OVERLAY = "dfe-receiver-main-values"
FETCHER = "dfe-fetcher"


def _wire(app, tmp_path):
    """Attach a real local deploy repo with a deployed receiver."""
    app.state.settings.env = "dev"
    app.state.settings.deployment.target = "kubernetes"
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    gc = GitCrud(repo, default_registry())
    app.state.gitcrud = gc
    app.state.policy_store = PolicyStore(gc)
    gc.put(
        "helmvars",
        RECEIVER_OVERLAY,
        {"deploy": {"service": "dfe-receiver", "instance": "main"}},
        "test",
        message="test: deploy receiver",
    )
    return gc


def _receiver_body(name: str) -> dict:
    return {"source": name, "match": {"field": "_json.app", "value": name}}


def _fetcher_body(name: str, **fetcher) -> dict:
    return {
        "source": name,
        "schema": {"meta_schema": "meta/syslog"},
        "fetcher": {
            "source_type": "crates_io",
            "config": {"crates": ["dfe-fetcher"]},
            **fetcher,
        },
    }


def _rules(gc) -> list[str]:
    """The ``_source`` each compiled receiver row sets, in row order."""
    doc = gc.get("helmvars", RECEIVER_OVERLAY)
    rows = doc.get("config", {}).get("rules", {}).get("rules", [])
    return [row["set"]["_source"]["value"] for row in rows]


class TestACreateReusesWhatItHasRead:
    """What one create builds and parses must not follow the number of sources already deployed."""

    LOADER_OVERLAY = "dfe-loader-main-values"

    @pytest.mark.parametrize("deployed", [1, 3])
    def test_a_create_builds_no_column_and_gives_ruamel_the_loader_map_three_times(
        self, client, app, admin_headers, tmp_path, monkeypatch, deployed
    ):
        from ruamel.yaml import YAML

        from dfe_engine.schema.schema_builder_v2 import SchemaBuilderV2

        meta = Path(app.state.settings.schemas.schemas_dir) / "meta"
        meta.mkdir(exist_ok=True)
        (meta / "fw.yaml").write_text("columns:\n  - { name: a, type: string }\n", encoding="utf-8")
        gc = _wire(app, tmp_path)
        # A published install renders each app's config, which reads the overlay just written.
        monkeypatch.setattr(app.state.settings.deployment, "target", "docker")
        monkeypatch.setattr(
            app.state.settings.deployment, "app_config_dir", str(tmp_path / "app-config")
        )
        gc.put(
            "helmvars",
            self.LOADER_OVERLAY,
            {"deploy": {"service": "dfe-loader", "instance": "main"}},
            "test",
            message="test: deploy loader",
        )

        def create(name: str) -> None:
            body = {**_receiver_body(name), "schema": {"meta_schema": "meta/fw"}}
            resp = client.post("/api/v1/sources", json=body, headers=admin_headers)
            assert resp.status_code == 201, resp.text

        for index in range(deployed):
            name = f"held{index}"
            create(name)
            mark_deployed(client.app.state.settings, name)
            # A deploy ends in this reconcile, which lists its table.
            client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        built: list[str] = []
        loader_maps: list[str] = []
        build, load = SchemaBuilderV2.load_columns_for_source_version, YAML.load

        def counting_build(builder, source, **kwargs):
            built.append(source.source)
            return build(builder, source, **kwargs)

        def counting_load(yaml, stream):
            if "table_schema_versions" in stream.getvalue():
                loader_maps.append(stream.name)
            return load(yaml, stream)

        monkeypatch.setattr(SchemaBuilderV2, "load_columns_for_source_version", counting_build)
        monkeypatch.setattr(YAML, "load", counting_load)
        create("measured")

        assert built == []
        overlay = str(gc.repo_path / gc.resource_class("helmvars").directory)
        # The read-backs of the new overlay and of the rendered config, then the config it
        # replaces, which says whether the loader has to restart. libyaml reads the stored overlay.
        assert [name.startswith(overlay) for name in loader_maps] == [False] * 3

    def test_routing_applied_to_a_read_overlay_leaves_the_next_read_alone(self, app, tmp_path):
        from dfe_engine.appmgmt import catalogue, routing
        from dfe_engine.yaml_utils import yaml_parse_scope

        gc = _wire(app, tmp_path)
        receiver = catalogue.descriptor("dfe-receiver")
        changed = {name: ["changed"] for name in receiver.routing_paths}
        with yaml_parse_scope():
            first = gc.get("helmvars", RECEIVER_OVERLAY)
            stored = copy.deepcopy(first)
            routing.apply(receiver, first, changed)

            # The first read parsed the file, and each one after it is a kept parse.
            for _ in range(2):
                again = gc.get("helmvars", RECEIVER_OVERLAY)
                assert again == stored
                routing.apply(receiver, again, changed)
                assert again != stored


class TestAnUndeployedSourceSetStillMarksTheLoaderConfigAsTheEngines:
    def test_the_values_file_and_the_rendered_config_keep_the_empty_map(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        from dfe_engine.api.deps import _registries
        from dfe_engine.source.registry import SourceRegistry

        gc = _wire(app, tmp_path)
        # A registry with no core source, so no table is deployed yet.
        _registries["source"] = SourceRegistry(crud=gc)
        monkeypatch.setattr(app.state.settings.deployment, "target", "docker")
        rendered = tmp_path / "app-config"
        monkeypatch.setattr(app.state.settings.deployment, "app_config_dir", str(rendered))
        gc.put(
            "helmvars",
            "dfe-loader-main-values",
            {"deploy": {"service": "dfe-loader", "instance": "main"}},
            "test",
            message="test: deploy loader",
        )

        resp = client.post("/api/v1/sources", json=_receiver_body("fw"), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        folder = gc.repo_path / gc.resource_class("helmvars").directory
        values = yaml_load(folder / "dfe-loader-main-values.yaml")
        assert values["config"]["routing"]["table_schema_versions"] == {}
        configs = [yaml_load(path) for path in rendered.rglob("*.yaml")]
        routed = [
            c["routing"] for c in configs if "source_to_table" in (c or {}).get("routing", {})
        ]
        assert routed
        assert all(routing["table_schema_versions"] == {} for routing in routed)


class TestReceiverRoutingFollowsTheSources:
    def test_creating_a_source_delivers_its_rule(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)

        resp = client.post("/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        assert resp.json()["apps_synced"] == ["dfe-receiver/main: sync routing"]
        assert resp.json()["apps_sync_error"] is None
        assert _rules(gc) == ["kvproof"]

    def test_disabling_a_source_withdraws_its_rule(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        client.post("/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers)

        resp = client.patch(
            "/api/v1/sources/kvproof", json={"state": "disabled"}, headers=admin_headers
        )

        assert resp.status_code == 200
        assert resp.json()["apps_synced"] == ["dfe-receiver/main: sync routing"]
        assert _rules(gc) == []

    def test_deleting_a_source_withdraws_its_rule(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        client.post("/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers)

        resp = client.delete("/api/v1/sources/kvproof", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["apps_synced"] == ["dfe-receiver/main: sync routing"]
        assert _rules(gc) == []

    def test_an_unchanged_write_is_not_a_commit(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        client.post("/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers)
        head = gc.head_revision()

        resp = client.put(
            "/api/v1/sources/kvproof",
            json={**_receiver_body("kvproof"), "description": "renamed"},
            headers=admin_headers,
        )

        assert resp.status_code == 200
        assert resp.json()["apps_synced"] == []
        assert gc.head_revision() == head

    def test_without_a_deploy_repo_the_write_still_lands(self, client, admin_headers):
        resp = client.post("/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers)
        assert resp.status_code == 201
        assert resp.json()["apps_synced"] == []
        assert resp.json()["apps_sync_error"] is None


REFUSED = "the deploy repo refused the overlay write"


def _refuse_overlay_writes(monkeypatch) -> None:
    """Every overlay write fails as a refused push does, and source writes do not."""
    from scalo.api import ProblemError

    from dfe_engine.api.v1 import sources as sources_module

    def _refused(*_args, **_kwargs):
        raise ProblemError(502, REFUSED, code="gitops_write_failed")

    monkeypatch.setattr(sources_module, "commit_overlay", _refused)


class TestACreateTheAppsDidNotFollowIsAccepted:
    """A stored source whose reconcile failed answers 202, so the status alone tells the two apart."""

    def test_the_create_answers_202_and_says_why(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        gc = _wire(app, tmp_path)
        _refuse_overlay_writes(monkeypatch)

        resp = client.post("/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers)

        assert resp.status_code == 202, resp.text
        assert REFUSED in resp.json()["apps_sync_error"]
        assert resp.json()["source"] == "kvproof"
        assert client.get("/api/v1/sources/kvproof", headers=admin_headers).status_code == 200
        assert _rules(gc) == []

    def test_the_retry_then_brings_the_apps_into_step(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        gc = _wire(app, tmp_path)
        _refuse_overlay_writes(monkeypatch)
        client.post("/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers)
        monkeypatch.undo()

        resp = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert _rules(gc) == ["kvproof"]

    def test_a_catalogue_create_answers_the_same(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        _wire(app, tmp_path)
        _refuse_overlay_writes(monkeypatch)

        resp = client.post(
            "/api/v1/sources/from-catalogue",
            json={"entries": [{"entry": "okta", "intake": "beats"}]},
            headers=admin_headers,
        )

        assert resp.status_code == 202, resp.text
        assert resp.json()["apps_sync_error"]


class TestFetcherInstancesFollowTheSources:
    def test_a_fetcher_source_gets_its_rule_but_no_instance_before_deploy(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)

        resp = client.post("/api/v1/sources", json=_fetcher_body("crates"), headers=admin_headers)

        assert resp.status_code == 201, resp.text
        assert _rules(gc) == ["crates"]
        assert "dfe-fetcher-crates-values" not in gc.list("helmvars")

    def test_a_deployed_fetcher_source_gets_its_instance(
        self, client, app, admin_headers, tmp_path
    ):

        gc = _wire(app, tmp_path)
        client.post("/api/v1/sources", json=_fetcher_body("crates"), headers=admin_headers)
        # The deploy endpoint needs ClickHouse. Marking the version deployed is
        # the part of it the reconcile reads.
        mark_deployed(client.app.state.settings, "crates")

        resp = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["changes"] == [f"{FETCHER}/crates: deploy instance"]
        doc = gc.get("helmvars", "dfe-fetcher-crates-values")
        assert doc["config"]["sources"]["crates_io"]["topic"] == "crates"

    def test_disabling_removes_a_deployed_instance(self, client, app, admin_headers, tmp_path):

        gc = _wire(app, tmp_path)
        client.post("/api/v1/sources", json=_fetcher_body("crates"), headers=admin_headers)
        mark_deployed(client.app.state.settings, "crates")
        assert (
            client.post("/api/v1/sources/reconcile-apps", headers=admin_headers).status_code == 200
        )
        assert "dfe-fetcher-crates-values" in gc.list("helmvars")

        resp = client.patch(
            "/api/v1/sources/crates", json={"state": "disabled"}, headers=admin_headers
        )

        assert resp.status_code == 200
        assert "dfe-fetcher/crates: undeploy instance" in resp.json()["apps_synced"]
        assert "dfe-fetcher-crates-values" not in gc.list("helmvars")
        assert _rules(gc) == []

    def test_reconcile_apps_reports_what_it_wrote(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        client.post("/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers)
        # A hand edit over the derived block is drift the reconcile undoes.
        doc = gc.get("helmvars", RECEIVER_OVERLAY)
        doc["config"]["rules"]["rules"] = []
        gc.put("helmvars", RECEIVER_OVERLAY, doc, "test", message="test: hand edit")

        resp = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "changes": ["dfe-receiver/main: sync routing"],
            "restart_required": [],
            "topics_removed": [],
            "topics_pending_removal": [],
        }
        assert _rules(gc) == ["kvproof"]

    def test_an_overlay_its_contract_refuses_costs_only_its_own_app(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        gc = _wire(app, tmp_path)
        ghost = "dfe-fetcher-ghost-values"
        deploy = {"service": "dfe-fetcher", "instance": "ghost"}
        gc.put("helmvars", ghost, {"deploy": deploy}, "test", message="test: deploy ghost")
        commit = sources.commit_overlay

        def refuse_receiver(request, user, change, *args, **kwargs):
            if change.overlay_name == RECEIVER_OVERLAY:
                raise RefusedConfigError({"config.rules": "config.rules holds 7"})
            return commit(request, user, change, *args, **kwargs)

        monkeypatch.setattr(sources, "commit_overlay", refuse_receiver)
        created = client.post(
            "/api/v1/sources", json=_receiver_body("kvproof"), headers=admin_headers
        )

        said = "an app overlay was not written; the engine log has the reason"
        assert created.json()["apps_sync_error"] == said
        assert ghost not in gc.list("helmvars")

    def test_reconcile_apps_without_a_deploy_repo_is_503(self, client, admin_headers):
        resp = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)
        assert resp.status_code == 503

    def test_a_viewer_cannot_reconcile(self, client, app, viewer_headers, tmp_path):
        _wire(app, tmp_path)
        resp = client.post("/api/v1/sources/reconcile-apps", headers=viewer_headers)
        assert resp.status_code == 403


class _RecordingForge:
    """Opens each review PR as a forge would, recording its branch."""

    def __init__(self) -> None:
        self.heads: list[str] = []

    def open_pull_request(self, *, head, base, title, body) -> PullRequest:
        self.heads.append(head)
        return PullRequest(
            number=len(self.heads), url=f"http://forge/pr/{len(self.heads)}", branch=head
        )


class _Store:
    def __init__(self) -> None:
        self.saved: list[tuple[bool, bool | None]] = []

    def save_deploy(self, result, source, *, deployed: bool | None = None) -> None:
        self.saved.append((result.applied, deployed))


GHOST = "dfe-fetcher-ghost-values"
MERGED = MergedReview("sources/crates", "1.0.0")


class TestAMergedReviewsOverlaysCommitToMain:
    """Production+team: the converge of a merged deploy review commits the overlays it compiles.

    The regression this guards: every overlay a merged deploy compiled went to a
    second review that nothing merged, so the deploy never went live. Any other
    overlay write still opens a review.
    """

    def _held_deploy_merged(self, client, app, admin_headers, tmp_path) -> tuple:
        """Main as a merged deploy review leaves it, before the converge reconciles the apps.

        The fetcher source is deployed with no instance and the receiver has no rule
        for it. A stale fetcher instance names no source, so the reconcile removes it.
        """
        from dfe_engine.api.deps import _registries

        gc = _wire(app, tmp_path)
        assert (
            client.post(
                "/api/v1/sources", json=_fetcher_body("crates"), headers=admin_headers
            ).status_code
            == 201
        )
        doc = gc.get("helmvars", RECEIVER_OVERLAY)
        doc["config"]["rules"]["rules"] = []
        gc.put("helmvars", RECEIVER_OVERLAY, doc, "test", message="test: before the deploy")
        gc.put(
            "helmvars",
            GHOST,
            {"deploy": {"service": FETCHER, "instance": "ghost"}},
            "test",
            message="test: stale instance",
        )
        mark_deployed(client.app.state.settings, "crates")
        app.state.settings.env = "production"
        app.state.settings.gitops.mode = "team"
        forge = _RecordingForge()
        app.state.forge = forge
        return gc, forge, _registries["source"]

    def _reconcile(self, app, registry, follows_review: MergedReview | None, store=None):
        """The apps reconcile a source deploy ends in, run as the converge runs it."""
        from dfe_engine.api.v1 import sources as sources_module
        from dfe_engine.auth.models import AuthContext
        from dfe_engine.source.deployment import SchemaDeployResult

        return sources_module._record_source_deploy(
            store or _Store(),  # ty: ignore[invalid-argument-type]  # a stand-in carrying only the call this path makes
            SchemaDeployResult(
                source_name="crates", version="1.0.0", dry_run=False, applied=True, create_table=""
            ),
            registry.get_source("crates"),
            "crates",
            "1.0.0",
            AuthContext(user_id="engine"),
            registry,
            Request({"type": "http", "app": app, "headers": []}),
            ReviewRouting(),
            follows_review=follows_review,
        )

    def test_the_record_reads_applied_only_once_the_apps_reconcile(
        self, client, app, admin_headers, tmp_path
    ):
        # A reader polling for applied must not see it before the overlays land.
        _gc, _forge, registry = self._held_deploy_merged(client, app, admin_headers, tmp_path)
        store = _Store()

        self._reconcile(app, registry, MERGED, store)

        assert store.saved == [(False, True)]

    def test_the_converge_commits_drift_from_a_direct_write_and_opens_no_review(
        self, client, app, admin_headers, tmp_path
    ):
        # An overlay out of step with main and no merged deploy pending: a home-org
        # recompile in production+team leaves exactly this behind.
        from dfe_engine.api.v1 import sources as sources_module

        gc, forge, _registry = self._held_deploy_merged(client, app, admin_headers, tmp_path)
        before = gc.head_revision()
        # A record whose source main lacks, which a pass that finishes deletes takes down.
        records = SourceDeploymentStore.from_settings(app.state.settings)
        records.retire_source_records("gone")
        deletes_only = functools.partial(sources_module.converge_merged_deploys, app, deploys=False)
        assert client.portal.call(deletes_only) == sources_module.MergedDeploysPass()
        assert "gone" in records.recorded_names()
        assert gc.head_revision() == before

        request = Request({"type": "http", "app": app, "headers": []})
        outcome = sources_module.MergedDeploysPass()
        client.portal.call(sources_module._converge_derived_drift, app, request, _registry, outcome)

        assert "dfe-receiver/main: sync routing" in outcome.drift
        assert forge.heads == []
        assert _rules(gc) == ["crates"]
        commits = _commits_since(gc, before)
        assert commits
        for message in commits:
            assert any(
                line.startswith("DFE-Follows-Review: main@") for line in message.splitlines()
            )

    def test_the_converge_commits_every_overlay_to_main_and_opens_no_review(
        self, client, app, admin_headers, tmp_path
    ):
        gc, forge, registry = self._held_deploy_merged(client, app, admin_headers, tmp_path)
        before = gc.head_revision()

        apps = self._reconcile(app, registry, MERGED)

        assert apps.error is None
        assert sorted(apps.changes) == [
            "dfe-fetcher/crates: deploy instance",
            "dfe-fetcher/ghost: undeploy instance",
            "dfe-receiver/main: sync routing",
        ]
        assert forge.heads == []
        assert _rules(gc) == ["crates"]
        instance = gc.get("helmvars", "dfe-fetcher-crates-values")
        assert instance["config"]["sources"]["crates_io"]["topic"] == "crates"
        assert GHOST not in gc.list("helmvars")
        # One commit per overlay, each the engine's and naming the review it follows.
        commits = _commits_since(gc, before)
        assert len(commits) == 3
        for message in commits:
            assert message.startswith("cfg(dfe-")
            assert "DFE-Actor: engine" in message.splitlines()
            assert "DFE-Follows-Review: sources/crates@1.0.0" in message.splitlines()

    @pytest.mark.parametrize("write", ["deploy reconcile", "reconcile-apps"])
    def test_a_derived_write_with_no_merged_review_commits_to_main_citing_its_head(
        self, client, app, admin_headers, tmp_path, write
    ):
        # Compiled from main, so it never waits on a review: one would never be merged.
        gc, forge, registry = self._held_deploy_merged(client, app, admin_headers, tmp_path)
        before = gc.head_revision()

        if write == "deploy reconcile":
            self._reconcile(app, registry, None)
        else:
            resp = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)
            assert resp.status_code == 200, resp.text

        assert forge.heads == []
        assert _rules(gc) == ["crates"]
        assert GHOST not in gc.list("helmvars")
        commits = _commits_since(gc, before)
        assert commits
        for message in commits:
            assert f"DFE-Follows-Review: main@{before[:12]}" in message.splitlines()

    def test_an_operator_overlay_write_still_opens_a_review(
        self, client, app, admin_headers, tmp_path
    ):
        gc, forge, _registry = self._held_deploy_merged(client, app, admin_headers, tmp_path)
        before = gc.head_revision()

        resp = client.put(
            "/api/v1/apps/dfe-receiver/main/scaling",
            json={"max_replicas": 4},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["review_required"] is True
        assert resp.json()["pr_url"] == "http://forge/pr/1"
        assert forge.heads
        assert all(head.startswith("dfe/helmvars/") for head in forge.heads)
        assert gc.head_revision() == before


class TestAMergedDeleteFinishesTheDelete:
    """A held delete leaves the deploy records until its review merges, and the converge drops them.

    Each pass runs on the app's loop, as in the engine. The write turn is a lock of that loop,
    so a waiter on another one never wakes.
    """

    def _deployed_then_merged_away(self, client, app, admin_headers, tmp_path):
        """crates deployed, then gone from main by a merge."""
        from dfe_engine.api.deps import _registries
        from dfe_engine.source.deployment import SchemaDeployResult, SourceDeploymentStore

        _wire(app, tmp_path)
        assert (
            client.post(
                "/api/v1/sources", json=_fetcher_body("crates"), headers=admin_headers
            ).status_code
            == 201
        )
        registry = _registries["source"]
        store = SourceDeploymentStore(
            builds_dir=tmp_path / "builds",
            plans_dir=tmp_path / "plans",
            deploys_dir=tmp_path / "deploys",
        )
        store.save_deploy(
            SchemaDeployResult(
                source_name="crates",
                version="1.0.0",
                dry_run=False,
                applied=True,
                create_table="",
            ),
            registry.get_source("crates"),
        )
        # The merge takes the definition off main and leaves this store's records.
        registry.delete_source("crates", created_by="test")
        return registry, store

    def test_only_an_operator_source_gone_from_main_is_found(
        self, client, app, admin_headers, tmp_path
    ):
        from dfe_engine.api.v1.sources import source_work
        from dfe_engine.schema.core_schema import landing_table_name

        registry, store = self._deployed_then_merged_away(client, app, admin_headers, tmp_path)
        landing = landing_table_name()
        # A main that lists no source at all reads as unread, so one stays.
        kept = _fetcher_body("pallets")
        assert client.post("/api/v1/sources", json=kept, headers=admin_headers).status_code == 201
        registry.delete_source(landing, created_by="test", core_reconcile=True)
        (store.deploys_dir / f"{landing}.yaml").write_text(f"source: {landing}\n", encoding="utf-8")

        assert source_work(registry, store).deletes == ["crates"]

    def test_a_record_that_cant_be_read_is_named_and_stops_nothing(
        self, client, app, admin_headers, tmp_path
    ):
        from dfe_engine.api.v1.sources import source_work

        registry, store = self._deployed_then_merged_away(client, app, admin_headers, tmp_path)
        (store.deploys_dir / "torn.yaml").write_text("a: [", encoding="utf-8")
        (store.deploys_dir / "older.yaml").write_text("versions: 3", encoding="utf-8")

        work = source_work(registry, store)

        assert work.damaged == ["older", "torn"]
        # Main has neither, so their records go too.
        assert work.deletes == ["crates", "older", "torn"]

    def test_a_main_that_lists_no_source_deletes_nothing(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        # An unread main lists no source at all, core ones included.
        from dfe_engine.api.v1.sources import source_work

        registry, store = self._deployed_then_merged_away(client, app, admin_headers, tmp_path)
        monkeypatch.setattr(registry, "stored_names", list)

        assert source_work(registry, store).deletes == []

    @pytest.mark.parametrize("search_down", [False, True], ids=["search up", "search down once"])
    def test_the_converge_takes_down_search_view_and_records_and_no_topic(
        self, client, app, admin_headers, tmp_path, monkeypatch, search_down
    ):
        from dfe_engine.api.v1 import sources as sources_module

        registry, store = self._deployed_then_merged_away(client, app, admin_headers, tmp_path)
        search = FakeHyperDX(reachable=not search_down)
        search.sources["crates"] = {}
        monkeypatch.setattr(app.state, "hyperdx_client", search, raising=False)
        calls: list[tuple[str, object]] = []
        monkeypatch.setattr(
            sources_module.SourceDeploymentStore,
            "from_settings",
            classmethod(lambda _cls, _s: store),
        )
        monkeypatch.setattr(
            sources_module,
            "_remove_topics_named",
            lambda name, topics, _settings: (
                calls.append(("topics", (name, topics))),
                (topics, []),
            )[1],
        )

        async def _rebuild(*, registry, settings, sources, state):
            calls.append(("all_sources", tuple(sources)))

        monkeypatch.setattr(sources_module, "_rebuild_all_sources", _rebuild)

        outcome = client.portal.call(sources_module.converge_merged_deploys, app)

        assert calls == [("all_sources", ("crates",))]
        if search_down:
            # No error, so the trigger does not back off, and the record keeps the delete due.
            assert outcome.deleted == []
            assert outcome.errors == []
            assert list(search.sources) == ["crates"]
            assert sources_module.source_work(registry, store).deletes == ["crates"]
            search.reachable = True
            outcome = client.portal.call(sources_module.converge_merged_deploys, app)

        assert outcome.deleted == ["crates"]
        assert outcome.errors == []
        assert search.sources == {}
        assert store.load_deploy_document("crates") is None
        assert sources_module.source_work(registry, store).deletes == []

    def test_a_source_taking_the_name_before_search_answers_is_still_deployed(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        from dfe_engine.api.v1 import sources as sources_module

        registry, store = self._deployed_then_merged_away(client, app, admin_headers, tmp_path)
        monkeypatch.setattr(
            app.state, "hyperdx_client", FakeHyperDX(reachable=False), raising=False
        )
        monkeypatch.setattr(
            sources_module.SourceDeploymentStore,
            "from_settings",
            classmethod(lambda _cls, _s: store),
        )
        client.portal.call(sources_module.converge_merged_deploys, app)

        created = client.post(
            "/api/v1/sources", json=_fetcher_body("crates"), headers=admin_headers
        )
        assert created.status_code == 201, created.text
        registry.set_deployed_version("crates", "1.0.0", created_by="test")

        assert ("crates", "1.0.0") in sources_module.source_work(registry, store).deploys


def _commits_since(gc, revision: str | None) -> list[str]:
    """The message of every commit main gained after *revision*."""
    exclude = [ObjectID(revision.encode())] if revision else []
    with Repo(str(gc.repo_path)) as repo:
        return [entry.commit.message.decode() for entry in repo.get_walker(exclude=exclude)]


class TestADirectDeleteIsFinishedByAPass:
    """What a delete can't take down at once stays on its record, which the next pass reads."""

    @pytest.fixture
    def kafka(self, monkeypatch) -> list[str]:
        """The topics deleted."""
        from dfe_engine.kafka import topics

        gone: list[str] = []

        def remove(names, **_kwargs):
            gone.extend(names)
            return topics.TopicRemoveResult(removed=list(names))

        monkeypatch.setattr(topics, "topics_managed", lambda _settings: True)
        monkeypatch.setattr(topics, "remove_topics", remove)
        return gone

    def _delete(self, client, admin_headers, how: str) -> None:
        if how == "delete":
            resp = client.delete("/api/v1/sources/crates", headers=admin_headers)
            assert resp.json()["message"] == "deleted", resp.text
            return
        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "delete", "sources": ["crates"]},
            headers=admin_headers,
        )
        assert resp.json()["succeeded"] == ["crates"], resp.text

    def test_a_delete_that_finds_no_source_leaves_the_topics_of_that_name(
        self, client, app, admin_headers, tmp_path, kafka
    ):
        from dfe_engine.api.v1 import sources as sources_module

        _wire(app, tmp_path)
        body = {"action": "delete", "sources": ["crates"]}

        resp = client.post("/api/v1/sources/bulk", json=body, headers=admin_headers)
        client.post("/api/v1/sources", json=_receiver_body("other"), headers=admin_headers)
        client.portal.call(sources_module.converge_merged_deploys, app)

        assert (resp.status_code, kafka) == (200, [])

    @pytest.mark.parametrize("how", ["delete", "bulk"])
    @pytest.mark.parametrize("fault", ["search", "all_sources", "stopped"])
    def test_the_rest_goes_once_what_failed_is_back(
        self, client, app, admin_headers, tmp_path, monkeypatch, kafka, how, fault
    ):
        from dfe_engine.api.v1 import sources as sources_module
        from dfe_engine.source.deployment import SourceDeploymentStore

        _wire(app, tmp_path)
        search = FakeHyperDX(reachable=fault != "search")
        search.sources["crates"] = {}
        monkeypatch.setattr(app.state, "hyperdx_client", search, raising=False)
        rebuilds: list[list[str]] = []
        works = [fault != "all_sources"]

        def rebuild(*, changed, **_kwargs) -> int | None:
            rebuilds.append(list(changed))
            return 1 if works[0] else None

        monkeypatch.setattr("dfe_engine.clickhouse.all_sources.try_rebuild_all_sources", rebuild)
        body = _receiver_body("crates")
        assert client.post("/api/v1/sources", json=body, headers=admin_headers).status_code == 201
        mark_deployed(app.state.settings, "crates")
        store = SourceDeploymentStore.from_settings(app.state.settings)

        if fault == "stopped":
            # The engine ends between the commit and the clean-up.
            async def never(*_args, **_kwargs) -> list[str]:
                return []

            with monkeypatch.context() as stopped:
                stopped.setattr(sources_module, "_finish_deletes", never)
                self._delete(client, admin_headers, how)
        else:
            self._delete(client, admin_headers, how)
        assert (store.load_deploy_document("crates") is None) is (fault == "all_sources")

        search.reachable, works[0] = True, True
        before = len(rebuilds)
        outcome = client.portal.call(sources_module.converge_merged_deploys, app)

        assert (outcome.deleted, outcome.waiting) == (
            [] if fault == "all_sources" else ["crates"],
            [],
        )
        # The direct delete takes the topic, and a pass takes none.
        assert kafka == ["crates_land"]
        assert len(rebuilds) == before + 1
        assert search.sources == {}
        assert store.load_deploy_document("crates") is None

    def test_a_delete_that_takes_everything_down_leaves_no_record(
        self, client, app, admin_headers, tmp_path, monkeypatch, kafka
    ):
        from dfe_engine.api.v1 import sources as sources_module
        from dfe_engine.source.deployment import SourceDeploymentStore

        async def rebuilt(**_kwargs) -> None:
            return None

        monkeypatch.setattr(sources_module, "_rebuild_all_sources", rebuilt)
        _wire(app, tmp_path)
        body = _receiver_body("crates")
        assert client.post("/api/v1/sources", json=body, headers=admin_headers).status_code == 201

        self._delete(client, admin_headers, "delete")

        store = SourceDeploymentStore.from_settings(app.state.settings)
        assert store.load_deploy_document("crates") is None

    def test_a_source_that_took_the_name_keeps_its_search_source(
        self, client, app, admin_headers, tmp_path, monkeypatch, kafka
    ):
        from dfe_engine.api.deps import _registries
        from dfe_engine.api.v1 import sources as sources_module
        from dfe_engine.api.write_turn import write_turn

        _wire(app, tmp_path)
        search = FakeHyperDX(reachable=False)
        search.sources["crates"] = {}
        monkeypatch.setattr(app.state, "hyperdx_client", search, raising=False)
        body = _receiver_body("crates")
        assert client.post("/api/v1/sources", json=body, headers=admin_headers).status_code == 201
        mark_deployed(app.state.settings, "crates")
        self._delete(client, admin_headers, "delete")
        kafka.clear()
        search.reachable = True
        # What the new source's deploy writes under the same name.
        search.sources["crates"] = {"from": "the new source"}

        async def scenario():
            request = Request({"type": "http", "method": "PUT", "app": app, "headers": []})
            async with write_turn(request):
                waiting = asyncio.create_task(sources_module.converge_merged_deploys(app))
                async with asyncio.timeout(60):
                    while not (queued_for_turn(app) or waiting.done()):
                        await asyncio.sleep(0.01)
                assert not waiting.done()
                _registries["source"].create_source_from_write(_receiver_body("crates"))
            return await waiting

        outcome = client.portal.call(scenario)

        assert (outcome.deleted, kafka) == ([], [])
        assert search.sources == {"crates": {"from": "the new source"}}


@pytest.mark.parametrize(
    ("env", "mode", "repo"),
    [
        ("dev", "team", True),
        ("production", "solo", True),
        ("production", "team", True),
        ("production", "solo", False),
    ],
)
def test_every_engine_finishes_a_left_delete_on_a_timer(api_settings, tmp_path, env, mode, repo):
    from fastapi.testclient import TestClient

    from dfe_engine.api.app import create_app
    from dfe_engine.settings import GitopsSettings
    from dfe_engine.source.deployment import SourceDeploymentStore

    api_settings.env = env
    api_settings.gitops = GitopsSettings(
        enabled=repo,
        mode=mode,
        local_path=str(tmp_path / "deploy"),
        push=False,
        converge_interval_seconds=0.2,
    )
    application = create_app(settings=api_settings)

    with TestClient(application):
        state = application.state
        assert (getattr(state, "merged_deploy_converge", None) is not None) is repo
        assert (getattr(state, "source_delete_retry", None) is None) is repo
        search = FakeHyperDX()
        state.hyperdx_client = search
        records = SourceDeploymentStore.from_settings(state.settings)
        # Twice, because the pass the engine starts with can take the first.
        for _ in range(2):
            # Only an engine with a deploy repo holds packs to the console.
            if repo:
                search.packs["gone"] = {
                    "digest": "",
                    "applied": True,
                    "objects": [],
                    "teams": [],
                }
            search.sources["gone"] = {}
            records.retire_source_records("gone")
            deadline = time.monotonic() + 30
            while search.packs or search.sources or "gone" in records.recorded_names():
                assert time.monotonic() < deadline, "no pass ran by itself"
                time.sleep(0.05)


class TestOneFetcherRunsEveryFetchedSourceOnCompose:
    """A published Compose install runs one fetcher, so a source it cannot take is refused at save."""

    def _published(self, app, tmp_path, monkeypatch, *, hosted: str = "") -> None:
        """Move the deployment onto a published install: Compose, rendered config, no index."""
        from dfe_engine.settings import get_settings

        # The route reads the app's settings and the save gate the process's.
        found = (app.state.settings.deployment, get_settings().deployment)
        for deployment in {id(d): d for d in found}.values():
            monkeypatch.setattr(deployment, "target", "docker")
            monkeypatch.setattr(deployment, "app_config_dir", str(tmp_path / "app-config"))
            monkeypatch.setattr(deployment, "app_env_dir", "")
            monkeypatch.setattr(deployment, "hosted_instances", hosted)

    def _running(self, client, admin_headers, name: str, **fetcher) -> None:

        body = _fetcher_body(name, **{k: v for k, v in fetcher.items() if v is not None})
        created = client.post("/api/v1/sources", json=body, headers=admin_headers)
        assert created.status_code == 201, created.text
        mark_deployed(client.app.state.settings, name)
        assert (
            client.post("/api/v1/sources/reconcile-apps", headers=admin_headers).status_code == 200
        )

    def _polled(self, tmp_path) -> dict:
        from dfe_engine.yaml_utils import yaml_load

        rendered = yaml_load(tmp_path / "app-config" / FETCHER / "fetcher.yaml")
        return rendered["sources"]

    def test_a_clashing_source_is_refused_and_the_running_one_keeps_running(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        self._save_gate(app, tmp_path)
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")

        # crates_io is one flat stanza per process, and this name sorts first.
        refused = client.post(
            "/api/v1/sources", json=_fetcher_body("crates-a"), headers=admin_headers
        )

        assert refused.status_code in (400, 422), refused.text
        assert "cannot share the one dfe-fetcher this deployment runs" in refused.text
        assert "config.sources.crates_io" in refused.text
        assert self._polled(tmp_path)["crates_io"]["topic"] == "crates-b"

    def _save_gate(self, app, tmp_path):
        """A deploy repo, and a registry that runs the source save gate with the engine's orgs."""
        from dfe_engine.api.deps import _registries
        from dfe_engine.source.registry import SourceRegistry

        gc = _wire(app, tmp_path)
        _registries["source"] = SourceRegistry(crud=gc)
        return gc

    def _stored_before_the_upgrade(self, gc, monkeypatch, *names: str) -> None:
        """Store each instance's org fields as an engine stored them before records went unassigned."""
        from dfe_engine.appmgmt import appconfig, instances

        with monkeypatch.context() as patch:
            # An upgrade writes nothing, so the write check never judged these.
            patch.setattr(appconfig, "_write_settings", None)
            for name in names:
                overlay = instances.instance_of(FETCHER, name).overlay_name
                doc = gc.get(instances.HELMVARS_CLASS, overlay)
                doc["config"]["org_id"] = doc["config"]["default_org_id"] = "default"
                gc.put(instances.HELMVARS_CLASS, overlay, doc, "test", message="test: old overlay")

    @pytest.mark.parametrize("newcomer", [True, False], ids=["new-source", "reconcile"])
    def test_overlays_stored_before_an_upgrade_are_rewritten(
        self, client, app, admin_headers, tmp_path, monkeypatch, newcomer
    ):
        from dfe_engine.appmgmt import instances

        gc = self._save_gate(app, tmp_path)
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")
        self._running(
            client, admin_headers, "pypi-a", source_type="pypi", config={"packages": ["scalo"]}
        )
        self._stored_before_the_upgrade(gc, monkeypatch, "crates-b", "pypi-a")

        names = ["crates-b", "pypi-a"]
        polled = {"crates_io", "pypi"}
        if newcomer:
            self._running(
                client,
                admin_headers,
                "go-c",
                source_type="go_modules",
                config={"modules": ["golang.org/x/net"]},
            )
            names.append("go-c")
            polled.add("go_modules")
        else:
            resynced = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)
            assert resynced.status_code == 200, resynced.text

        for name in names:
            overlay = instances.instance_of(FETCHER, name).overlay_name
            doc = gc.get(instances.HELMVARS_CLASS, overlay)
            assert doc["config"]["org_id"] == "unassigned", name
        assert set(self._polled(tmp_path)) == polled

    @pytest.mark.parametrize(
        ("path", "value", "status"),
        [
            ("resources.limits.memory", "1Gi", 200),
            # The write changes what the sources derive, so it is judged as written.
            ("config.org_id", "acme", 409),
        ],
    )
    def test_an_edit_of_an_overlay_stored_before_an_upgrade_is_judged_on_what_it_changes(
        self, client, app, admin_headers, tmp_path, monkeypatch, path, value, status
    ):
        gc = self._save_gate(app, tmp_path)
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")
        self._running(
            client, admin_headers, "pypi-a", source_type="pypi", config={"packages": ["scalo"]}
        )
        self._stored_before_the_upgrade(gc, monkeypatch, "crates-b", "pypi-a")

        resp = client.put(
            f"/api/v1/helm/files/{FETCHER}-crates-b-values/vars/{path}",
            json={"value": value},
            headers=admin_headers,
        )

        assert resp.status_code == status, resp.text

    def test_an_overlay_the_repo_cannot_read_is_still_written_over(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        from dfe_engine.appmgmt import instances

        gc = self._save_gate(app, tmp_path)
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")
        overlay = instances.instance_of(FETCHER, "crates-b").overlay_name
        doc = gc.get(instances.HELMVARS_CLASS, overlay)
        directory = gc.resource_class(instances.HELMVARS_CLASS).directory
        (gc.repo_path / directory / f"{overlay}.yaml").write_text("a: [\n", encoding="utf-8")

        gc.put(instances.HELMVARS_CLASS, overlay, doc, "test", message="test: repair")

        assert gc.get(instances.HELMVARS_CLASS, overlay) == doc

    @pytest.mark.parametrize("broken", ["deleted", "unreadable"])
    def test_an_instance_whose_source_no_longer_compiles_is_judged_as_stored(
        self, client, app, admin_headers, tmp_path, monkeypatch, broken
    ):
        gc = self._save_gate(app, tmp_path)
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")
        if broken == "deleted":
            gc.delete("sources", "crates-b", "test", message="test: drop the source record")
        else:
            record = gc.repo_path / gc.resource_class("sources").directory / "crates-b.yaml"
            record.write_text("source: [\n", encoding="utf-8")

        refused = client.post(
            "/api/v1/sources", json=_fetcher_body("crates-a"), headers=admin_headers
        )

        assert refused.status_code in (400, 422), refused.text
        assert "its config.sources.crates_io.topic is already set" in refused.text

    @pytest.mark.parametrize(
        "upgraded", [False, True], ids=["as-compiled", "stored-before-upgrade"]
    )
    @pytest.mark.parametrize(
        ("running_org", "newcomer_org", "reason"),
        [
            # One org on both: the second crates_io stanza is the clash.
            ("acme", "acme", "its config.sources.crates_io.topic is already set"),
            # One process stamps one org on everything it emits.
            (None, "acme", "its config.org_id differs from crates-b's"),
        ],
    )
    def test_a_source_naming_an_org_is_judged_with_that_org(
        self,
        client,
        app,
        admin_headers,
        tmp_path,
        monkeypatch,
        running_org,
        newcomer_org,
        reason,
        upgraded,
    ):
        gc = self._save_gate(app, tmp_path)
        app.state.org_registry.create("acme", display_name="Acme")
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b", org=running_org)
        if upgraded:
            self._stored_before_the_upgrade(gc, monkeypatch, "crates-b")

        refused = client.post(
            "/api/v1/sources",
            json=_fetcher_body("crates-a", org=newcomer_org),
            headers=admin_headers,
        )

        assert refused.status_code in (400, 422), refused.text
        assert reason in refused.text
        assert self._polled(tmp_path)["crates_io"]["topic"] == "crates-b"

    def test_with_no_orgs_to_read_a_source_is_judged_by_its_org_name(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        self._save_gate(app, tmp_path)
        app.state.org_registry.create("acme", display_name="Acme")
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")
        monkeypatch.setattr("dfe_engine.source.registry._tenancy_reader", None)

        refused = client.post(
            "/api/v1/sources", json=_fetcher_body("crates-a", org="acme"), headers=admin_headers
        )

        assert refused.status_code in (400, 422), refused.text
        assert "its config.org_id differs from crates-b's" in refused.text
        assert "holds no orgs" not in refused.text

    @pytest.mark.parametrize("edited", ["crates-b", "pypi-a"])
    def test_an_env_value_the_published_install_cannot_deliver_is_refused_and_both_keep_running(
        self, client, app, admin_headers, tmp_path, monkeypatch, edited
    ):
        self._save_gate(app, tmp_path)
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")
        self._running(
            client,
            admin_headers,
            "pypi-a",
            source_type="pypi",
            config={"packages": ["scalo"]},
        )

        resp = client.put(
            f"/api/v1/apps/{FETCHER}/{edited}/config",
            json={"changes": {"extraEnv.ONLY_ME": "1"}},
            headers=admin_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "env_not_delivered"
        assert resp.json()["path"] == "extraEnv.ONLY_ME"
        polled = self._polled(tmp_path)
        assert polled["crates_io"]["topic"] == "crates-b"
        assert polled["pypi"]["topic"] == "pypi-a"

    def test_a_generic_helm_write_that_clashes_is_refused(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        gc = self._save_gate(app, tmp_path)
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")

        resp = client.put(
            f"/api/v1/helm/files/{FETCHER}-crates-a-values/vars/config.sources.crates_io.topic",
            json={"value": "crates-a"},
            headers=admin_headers,
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "shared_instance_conflict"
        assert f"{FETCHER}-crates-a-values" not in gc.list("helmvars")
        assert self._polled(tmp_path)["crates_io"]["topic"] == "crates-b"

    @pytest.mark.parametrize("way", ["source-save", "helm-write", "sync"])
    def test_a_clash_names_its_setting_to_a_caller_who_holds_no_org(
        self, client, app, admin_headers, api_settings, tmp_path, monkeypatch, way
    ):
        from dfe_engine.appmgmt import appconfig

        gc = self._save_gate(app, tmp_path)
        self._published(app, tmp_path, monkeypatch)
        self._running(client, admin_headers, "crates-b")
        pypi = _fetcher_body("pypi-a", source_type="pypi", config={"packages": ["scalo"]})
        if way == "sync":
            self._running(client, admin_headers, "pypi-a", **pypi["fetcher"])
            self._stored_before_the_upgrade(gc, monkeypatch, "crates-b", "pypi-a")
        with monkeypatch.context() as patch:
            patch.setattr(appconfig, "_write_settings", None)
            running = f"{FETCHER}-crates-b-values"
            gc.set_key("helmvars", running, "config.cursor.directory", "/x", "test")
        define_role(app, "engineer", ["source:*", "helmvars:*"], scoped=False)
        caller = caller_in_group(app, api_settings, "engineer", roles=["engineer"], org_ids=[])

        if way == "source-save":
            resp = caller.post("/api/v1/sources", json=pypi)
        elif way == "sync":
            resp = caller.post("/api/v1/sources", json=_receiver_body("edge"))
        else:
            url = f"/api/v1/helm/files/{FETCHER}-pypi-a-values/vars/config.sources.pypi.topic"
            resp = caller.put(url, json={"value": "pypi-a"})

        status = {"source-save": 422, "helm-write": 409, "sync": 202}
        assert resp.status_code == status[way], resp.text
        answer = resp.json()["apps_sync_error"] if way == "sync" else resp.text
        assert "config.cursor" in answer, resp.text
        if way == "helm-write":
            assert resp.json()["code"] == "shared_instance_conflict"

    def test_a_hand_made_instance_outside_the_hosted_set_is_refused(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):

        _wire(app, tmp_path)
        # Saved before the move, so the route's own check is what answers.
        for name in ("edge", "other"):
            body = {**_receiver_body(name), "transform": {"engine": "vrl"}}
            assert (
                client.post("/api/v1/sources", json=body, headers=admin_headers).status_code == 201
            )
            mark_deployed(client.app.state.settings, name)
        self._published(app, tmp_path, monkeypatch, hosted="dfe-transform-vrl=edge")

        other = client.post(
            "/api/v1/apps/dfe-transform-vrl/instances",
            json={"instance": "other", "values": {}},
            headers=admin_headers,
        )

        assert other.status_code == 409, other.text
        assert other.json()["code"] == "not_hosted"
        assert "only for the sources it was published with (edge)" in other.json()["detail"]


class TestTheReconcileReportsTheRestartsItsOwnWritesNeed:
    """Where the engine renders the app config, the write that rendered it reports.

    The regression these guard: a Compose stack deployed a transformed source,
    the engine wrote the instance overlay and rendered the transform's config
    from it, and the deploy answered nothing - so the operator ran nothing and no
    record ever moved. A transform is per-config, so the source's instance has no
    container until an ``up`` creates one from the index this render wrote.
    """

    TRANSFORM = "dfe-transform-elastic"
    RECREATE = f"recreate required: make apply SERVICES={TRANSFORM}-elreg"

    def _compose(self, app, tmp_path):
        """A deploy repo, the app-config directory a Compose stack mounts, and the env directory its make reads the index from."""
        gc = _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        app.state.settings.deployment.app_env_dir = str(tmp_path / "app-env")
        return gc

    def _deployed_transform_source(self, client, admin_headers, name: str) -> None:

        body = {
            "source": name,
            "match": {"field": "_source", "value": name},
            "transform": {"engine": "elastic"},
        }
        assert client.post("/api/v1/sources", json=body, headers=admin_headers).status_code == 201
        mark_deployed(client.app.state.settings, name)

    def test_a_new_transform_instance_names_the_container_to_bring_up(
        self, client, app, admin_headers, tmp_path
    ):
        from dfe_engine.appmgmt import appconfig

        gc = self._compose(app, tmp_path)
        # The render every deployment does at startup, before any source exists.
        appconfig.render_and_report(gc, app.state.settings)
        self._deployed_transform_source(client, admin_headers, "elreg")

        resp = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["changes"] == [f"{self.TRANSFORM}/elreg: deploy instance"]
        assert resp.json()["restart_required"] == [self.RECREATE]

    def test_a_new_variant_on_a_running_instance_names_the_restart(
        self, client, app, admin_headers, tmp_path
    ):
        # The variant is the app's own config.source.name, which the elastic
        # transform reads once at startup. The instance is already running here.
        from dfe_engine.appmgmt import appconfig

        gc = self._compose(app, tmp_path)
        appconfig.render_and_report(gc, app.state.settings)
        self._deployed_transform_source(client, admin_headers, "elreg")
        client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        resp = client.put(
            "/api/v1/sources/elreg",
            json={
                "source": "elreg",
                "match": {"field": "_source", "value": "elreg"},
                "transform": {"engine": "elastic", "variant": "filebeat.cisco_ios.default"},
            },
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["restart_required"] == [f"make apply SERVICES={self.TRANSFORM}-elreg"]
        doc = gc.get("helmvars", f"{self.TRANSFORM}-elreg-values")
        assert doc["config"]["source"]["name"] == "filebeat.cisco_ios.default"

    def test_a_delete_names_the_command_that_takes_the_container_away(
        self, client, app, admin_headers, tmp_path
    ):
        from dfe_engine.appmgmt import appconfig

        gc = self._compose(app, tmp_path)
        appconfig.render_and_report(gc, app.state.settings)
        self._deployed_transform_source(client, admin_headers, "elreg")
        client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)
        rendered = tmp_path / "app-config" / self.TRANSFORM / "elreg"
        assert rendered.is_dir()

        resp = client.delete("/api/v1/sources/elreg", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert f"{self.TRANSFORM}/elreg: undeploy instance" in resp.json()["apps_synced"]
        assert resp.json()["restart_required"].count(appconfig.REMOVE_HINT) == 1
        assert not rendered.exists()
        again = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)
        assert again.json()["restart_required"] == []

    def test_a_bulk_delete_names_the_same_command(self, client, app, admin_headers, tmp_path):
        from dfe_engine.appmgmt import appconfig

        gc = self._compose(app, tmp_path)
        appconfig.render_and_report(gc, app.state.settings)
        self._deployed_transform_source(client, admin_headers, "elreg")
        client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "delete", "sources": ["elreg"]},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["succeeded"] == ["elreg"]
        assert f"{self.TRANSFORM}/elreg: undeploy instance" in resp.json()["apps_synced"]
        assert resp.json()["restart_required"].count(appconfig.REMOVE_HINT) == 1
        assert resp.json()["apps_sync_error"] is None

    def test_a_bulk_state_change_reports_its_reconcile(self, client, app, admin_headers, tmp_path):
        self._compose(app, tmp_path)
        self._deployed_transform_source(client, admin_headers, "elreg")
        client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "dormant", "sources": ["elreg"]},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        assert f"{self.TRANSFORM}/elreg: undeploy instance" in resp.json()["apps_synced"]

    def test_the_deploying_write_reports_it_only_once(self, client, app, admin_headers, tmp_path):
        from dfe_engine.appmgmt import appconfig

        gc = self._compose(app, tmp_path)
        appconfig.render_and_report(gc, app.state.settings)
        self._deployed_transform_source(client, admin_headers, "elreg")
        client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        resp = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "changes": [],
            "restart_required": [],
            "topics_removed": [],
            "topics_pending_removal": [],
        }


class TestAWriteNobodyWaitsOnTakesTheWriteTurn:
    """A bulk deploy and the merged-deploy converge render in turn with the API's writes, so neither drops the other's instance."""

    ELASTIC = "dfe-transform-elastic"

    @pytest.fixture
    def threads(self):
        """The threads a test sends requests from."""
        return []

    @pytest.fixture
    def gate(self, client, threads):
        """Make events that hold work back. All are set and the requests joined before the client closes, so a failing test can't hang."""
        made: list[threading.Event] = []

        def make() -> threading.Event:
            made.append(threading.Event())
            return made[-1]

        yield make
        for event in made:
            event.set()
        for thread in threads:
            thread.join(20)

    def _compose(self, app, tmp_path, monkeypatch):
        from dfe_engine.appmgmt import appconfig

        gc = _wire(app, tmp_path)
        deployment = app.state.settings.deployment
        monkeypatch.setattr(deployment, "target", "docker")
        monkeypatch.setattr(deployment, "app_config_dir", str(tmp_path / "app-config"))
        monkeypatch.setattr(deployment, "app_env_dir", str(tmp_path / "app-env"))
        appconfig.render_and_report(gc, app.state.settings)

    def _fake_backends(self, monkeypatch, before_apply=None) -> None:
        """Stand in for ClickHouse, Kafka and HyperDX, leaving the record, the reconcile and the render real."""
        from dfe_engine.api.v1 import sources as sources_module

        def apply(name, registry, settings, version, dry_run):
            if before_apply is not None:
                before_apply(name)
            source = registry.get_source(name)
            return sources_module._AppliedSchema(
                source,
                version or "1.0.0",
                SimpleNamespace(columns=[], create_table_ddl="CREATE TABLE t"),
                {},
                1,
                "dfe",
                None,
            )

        def topics(source, settings, version_id, registry, gc):
            return SimpleNamespace(ensured=[], failed=[], removed=[], pending=[])

        async def nothing(**_kwargs):
            return True

        async def search(request, source, database, columns):
            return None, None

        monkeypatch.setattr(sources_module, "_apply_source_schema", apply)
        monkeypatch.setattr(sources_module, "_ensure_source_topics", topics)
        monkeypatch.setattr(sources_module, "_rebuild_all_sources", nothing)
        monkeypatch.setattr(sources_module, "_register_hyperdx_all_sources", nothing)
        monkeypatch.setattr(sources_module, "_sync_hyperdx_source", search)

    def _created(self, client, admin_headers, name: str) -> int:
        body = {
            "source": name,
            "match": {"field": "_source", "value": name},
            "transform": {"engine": "elastic"},
            "schema": {"meta_schema": "meta/syslog"},
        }
        return client.post("/api/v1/sources", json=body, headers=admin_headers).status_code

    def _write(self, client, admin_headers, statuses, threads) -> threading.Thread:
        """A request that adds the `late` source's instance, on its own thread."""

        def write() -> None:
            statuses.append(self._created(client, admin_headers, "late"))
            mark_deployed(client.app.state.settings, "late")
            synced = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)
            statuses.append(synced.status_code)

        thread = threading.Thread(target=write, daemon=True)
        threads.append(thread)
        thread.start()
        return thread

    def _stop_in_render(self, monkeypatch, gate) -> tuple[threading.Event, threading.Event]:
        """Stop the next render between listing the instances and writing the index."""
        from dfe_engine.appmgmt import appconfig

        listed, go_on = gate(), gate()
        prune = appconfig._prune_instance_dirs

        def paused_prune(app_root, keep):
            if app_root.name == self.ELASTIC and not listed.is_set():
                listed.set()
                go_on.wait(30)
            return prune(app_root, keep)

        monkeypatch.setattr(appconfig, "_prune_instance_dirs", paused_prune)
        return listed, go_on

    def _queued(self, app) -> bool:
        turn = getattr(app.state, "write_turn", None)
        return turn is not None and turn.statistics().tasks_waiting > 0

    def _wait_until(self, ready) -> bool:
        deadline = time.monotonic() + 10
        while not ready():
            if time.monotonic() > deadline:
                return False
            time.sleep(0.01)
        return True

    def _bulk_deploy(self, client, admin_headers, *names: str) -> list[str]:
        resp = client.post(
            "/api/v1/sources/bulk",
            json={"action": "deploy", "sources": list(names)},
            headers=admin_headers,
        )
        assert resp.status_code == 202, resp.text
        return [row["operation"].removeprefix("operations/") for row in resp.json()["deployments"]]

    def _finished(self, app, tasks: list[str]) -> bool:
        manager = app.state.task_manager
        return self._wait_until(
            lambda: all(manager.get(task).status == "completed" for task in tasks)
        )

    @pytest.mark.parametrize(
        ("path", "instances"),
        [
            ("drift", ["late"]),
            ("merged-deploy", ["early", "late"]),
            ("bulk-deploy", ["early", "late"]),
        ],
    )
    def test_a_write_during_it_keeps_every_instance(
        self, client, app, admin_headers, tmp_path, monkeypatch, gate, threads, path, instances
    ):
        from dfe_engine.api import deps
        from dfe_engine.api.v1 import sources as sources_module
        from dfe_engine.appmgmt import appconfig

        self._compose(app, tmp_path, monkeypatch)
        self._fake_backends(monkeypatch)
        assert self._created(client, admin_headers, "early") == 201
        if path == "merged-deploy":
            deps._registries["source"].set_deployed_version("early", "1.0.0")

            # The drift pass that follows would render again and hide what the deploy lost.
            async def no_drift(*_args):
                return []

            monkeypatch.setattr(sources_module, "_converge_derived_drift", no_drift)
        listed, go_on = self._stop_in_render(monkeypatch, gate)
        if path == "bulk-deploy":
            tasks = self._bulk_deploy(client, admin_headers, "early")
        else:
            converge = client.portal.start_task_soon(sources_module.converge_merged_deploys, app)

        assert listed.wait(10)
        statuses = []
        write = self._write(client, admin_headers, statuses, threads)
        assert self._wait_until(lambda: not write.is_alive() or self._queued(app))
        go_on.set()
        write.join(20)
        if path == "bulk-deploy":
            assert self._finished(app, tasks)
        else:
            assert converge.result(20).errors == []

        assert statuses == [201, 200]
        index = tmp_path / "app-env" / f"{self.ELASTIC}{appconfig.INSTANCE_INDEX_SUFFIX}"
        assert index.read_text(encoding="utf-8").split() == instances

    def test_the_converge_queues_behind_a_request(
        self, client, app, admin_headers, tmp_path, monkeypatch, gate, threads
    ):
        from dfe_engine.api.v1 import sources as sources_module

        self._compose(app, tmp_path, monkeypatch)
        listed, go_on = self._stop_in_render(monkeypatch, gate)
        statuses = []
        write = self._write(client, admin_headers, statuses, threads)
        assert listed.wait(10)

        converge = client.portal.start_task_soon(sources_module.converge_merged_deploys, app)
        assert self._wait_until(lambda: converge.done() or self._queued(app))
        assert not converge.done()
        go_on.set()

        assert converge.result(20).errors == []
        write.join(20)
        assert statuses == [201, 200]

    def test_a_batch_lets_a_request_in_between_its_sources(
        self, client, app, admin_headers, tmp_path, monkeypatch, gate, threads
    ):
        started = {"first": gate(), "second": gate()}
        release = {"first": gate(), "second": gate()}

        def held(name: str) -> None:
            started[name].set()
            release[name].wait(30)

        self._compose(app, tmp_path, monkeypatch)
        self._fake_backends(monkeypatch, before_apply=held)
        for name in started:
            assert self._created(client, admin_headers, name) == 201
        tasks = self._bulk_deploy(client, admin_headers, "first", "second")
        assert started["first"].wait(10)

        statuses = []

        def one_request() -> None:
            synced = client.post("/api/v1/sources/reconcile-apps", headers=admin_headers)
            statuses.append(synced.status_code)

        write = threading.Thread(target=one_request, daemon=True)
        threads.append(write)
        write.start()
        assert self._wait_until(lambda: not write.is_alive() or self._queued(app))
        release["first"].set()
        # The second source is still held, so a request queued behind it would not finish.
        write.join(10)
        finished_between = not write.is_alive()
        release["second"].set()
        write.join(20)

        assert finished_between
        assert statuses == [200]
        assert self._finished(app, tasks)

    def test_a_single_deploy_runs_in_its_requests_own_turn(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        # The route already holds the turn, so the deploy itself must not take it.
        self._compose(app, tmp_path, monkeypatch)
        self._fake_backends(monkeypatch)
        assert self._created(client, admin_headers, "early") == 201

        resp = client.post("/api/v1/sources/early/deploy", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["applied"] is True

    async def test_the_turn_is_not_reentrant(self, app):
        from dfe_engine.api.write_turn import background_write_turn, write_turn

        request = Request({"type": "http", "method": "POST", "app": app, "headers": []})

        async with write_turn(request):
            with pytest.raises(RuntimeError):
                async with background_write_turn(request):
                    pass
