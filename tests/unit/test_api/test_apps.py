#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_apps.py
#  Purpose:      Tests for the app-management router
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""End-to-end router behaviour against a real local deploy repo."""

from dataclasses import replace
from datetime import UTC, datetime

import httpx2
import pytest

from dfe_engine.appmgmt import argo_refresh, catalogue
from dfe_engine.auth.roles import RoleDefinition
from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.governance import PolicyStore
from dfe_engine.sampling.models import SampleResult
from tests.support.accounts import session_token
from tests.support.deployed_source import mark_deployed

VRL = "dfe-transform-vrl"
BASE = f"/api/v1/apps/{VRL}/edge"

# Carries no records, so nothing about it is derived from the sources.
UNROUTED = "dfe-ui"

VRL_SOURCE = ". = parse_json!(.message)\n.ts = to_timestamp!(.timestamp)\n"


def _wire(app, tmp_path, target: str = "kubernetes"):
    """Attach a real local-repo GitCrud and pick a deploy target."""
    app.state.settings.env = "dev"
    app.state.settings.deployment.target = target
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    gc = GitCrud(repo, default_registry())
    app.state.gitcrud = gc
    app.state.policy_store = PolicyStore(gc)
    return gc


def _define_source(client, headers, name: str, transform: dict | None = None):
    """Define the source a source-bound instance is named for.

    An instance of a source-bound app IS a source's processing step, so the
    source has to exist first. Idempotent: a repeat is a 409 the caller ignores.
    """
    body: dict = {"source": name, "match": {"field": "tags.collector.type", "value": name}}
    if transform is not None:
        body["transform"] = transform
    return client.post("/api/v1/sources", json=body, headers=headers)


def _define_fetcher_source(client, headers, name: str):
    """Define a fetcher-based source: a fetcher instance is named for one."""
    return client.post(
        "/api/v1/sources",
        json={
            "source": name,
            "schema": {"meta_schema": "meta/syslog"},
            "fetcher": {"source_type": "crates_io", "config": {"crates": ["dfe-fetcher"]}},
        },
        headers=headers,
    )


def _live_source(client, headers, name: str, transform: dict | None = None) -> bool:
    """Define a source and mark it deployed, as a source deploy leaves it.

    A transform or fetcher instance is derived state: it exists for a source that
    is active, deployed, and names that app. Returns whether the source is there,
    so a test using an illegal name still exercises the route it meant to.
    """

    if _define_source(client, headers, name, transform).status_code != 201:
        return False
    mark_deployed(client.app.state.settings, name)
    return True


def _deploy(client, headers, instance: str = "edge", values: dict | None = None):
    """Deploy a transform instance the way the source deploy does."""
    _live_source(client, headers, instance, {"engine": "vrl"})
    return client.post(
        f"/api/v1/apps/{VRL}/instances",
        json={"instance": instance, "values": values or {}},
        headers=headers,
    )


class TestCatalogue:
    def test_503_when_gitops_not_configured(self, client, admin_headers):
        resp = client.get("/api/v1/apps", headers=admin_headers)
        assert resp.status_code == 503
        assert resp.json()["code"] == "not_configured"

    def test_lists_every_app_with_no_instances(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        resp = client.get("/api/v1/apps", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        by_service = {e["service"]: e for e in resp.json()["items"]}
        assert VRL in by_service
        assert by_service[VRL]["instances"] == []
        assert by_service[VRL]["file_sets"][0]["language"] == "vrl"
        assert by_service["dfe-transform-elastic"]["file_sets"] == []

    def test_the_catalogue_marks_which_apps_are_transform_engines(
        self, client, app, admin_headers, tmp_path
    ):
        # dfe-ui #290 reproduced the dfe-transform- prefix rule to build its engine
        # picker. This field is what lets it drop that rule.
        _wire(app, tmp_path)
        listed = client.get("/api/v1/apps", headers=admin_headers).json()["items"]
        engines = {e["service"]: e["transform_engine"] for e in listed}
        assert engines[VRL] == "vrl"
        assert engines["dfe-transform-elastic"] == "elastic"
        assert engines["dfe-loader"] is None

    def test_the_marked_engines_are_the_ones_a_source_may_name(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        listed = client.get("/api/v1/apps", headers=admin_headers).json()["items"]
        marked = {e["transform_engine"] for e in listed if e["transform_engine"]}
        assert marked == catalogue.transform_engines()

    def test_the_catalogue_carries_the_manifests_display_name(
        self, client, app, admin_headers, tmp_path
    ):
        # The console labels an app from this field, so the name stays manifest data.
        _wire(app, tmp_path)
        listed = client.get("/api/v1/apps", headers=admin_headers).json()["items"]
        labels = {e["service"]: e["display_name"] for e in listed}
        assert labels["dfe-hyperdx"] == "Search"
        assert labels["dfe-loader"] is None

    def test_an_app_with_no_telemetry_reports_an_unknown_status(
        self, client, app, admin_headers, tmp_path
    ):
        # A bare object has no execute(), so a status that queried the otel tables fails here.
        from dfe_engine.api.deps import get_interactive_clickhouse_client

        _wire(app, tmp_path)
        app.dependency_overrides[get_interactive_clickhouse_client] = object
        try:
            resp = client.get("/api/v1/apps/dfe-hyperdx/default/status", headers=admin_headers)
        finally:
            app.dependency_overrides.pop(get_interactive_clickhouse_client)

        assert resp.status_code == 200, resp.text
        assert resp.json()["reporting"] is None
        assert resp.json()["telemetry_name"] == "dfe-hyperdx"

    @pytest.mark.parametrize(
        ("target", "service", "query", "samples", "expected"),
        [
            pytest.param(
                "docker", VRL, "", 0, "make apply SERVICES=dfe-transform-vrl-edge", id="one-each"
            ),
            pytest.param(
                "docker", "dfe-loader", "", 0, "make apply SERVICES=dfe-loader", id="app-wide"
            ),
            pytest.param("docker", VRL, "", 3, None, id="reporting"),
            pytest.param("kubernetes", VRL, "", 0, None, id="kubernetes"),
            pytest.param(
                "docker", "dfe-engine", "?process=dfe-hunt-runner", 0, None, id="a-process"
            ),
        ],
    )
    def test_a_silent_compose_instance_names_the_command_that_starts_it(
        self, client, app, admin_headers, tmp_path, target, service, query, samples, expected
    ):
        from dfe_engine.api.deps import get_interactive_clickhouse_client

        class Telemetry:
            def execute(self, sql, **_):
                return [(datetime.now(UTC), samples)] if "last_seen" in sql else []

        _wire(app, tmp_path, target=target)
        app.state.settings.deployment.app_config_dir = str(tmp_path / "apps")
        app.dependency_overrides[get_interactive_clickhouse_client] = Telemetry
        try:
            resp = client.get(f"/api/v1/apps/{service}/edge/status{query}", headers=admin_headers)
        finally:
            app.dependency_overrides.pop(get_interactive_clickhouse_client)

        assert resp.status_code == 200, resp.text
        assert resp.json()["reporting"] is (samples > 0)
        assert resp.json()["start_command"] == expected

    def test_only_the_engine_lists_processes_of_its_own(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        listed = client.get("/api/v1/apps", headers=admin_headers).json()["items"]
        processes = {e["service"]: e["processes"] for e in listed if e["processes"]}
        assert processes == {"dfe-engine": ["dfe-hunt-runner"]}

    def test_the_instance_summary_carries_the_display_name(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        client.post(
            "/api/v1/apps/dfe-hyperdx/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        got = client.get("/api/v1/apps/dfe-hyperdx/default", headers=admin_headers)
        assert got.status_code == 200, got.text
        assert got.json()["service"] == "dfe-hyperdx"
        assert got.json()["display_name"] == "Search"

    def test_the_routing_flag_matches_the_manifest(self, client, app, admin_headers, tmp_path):
        # Without it the UI can only find out by probing /routing for a 400.
        _wire(app, tmp_path)
        listed = client.get("/api/v1/apps", headers=admin_headers).json()["items"]
        assert {e["service"]: e["has_compiled_routing"] for e in listed} == {
            service: catalogue.descriptor(service).has_compiled_routing
            for service in catalogue.services()
        }

    def test_the_flag_predicts_what_the_routing_route_answers(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        client.post(
            f"/api/v1/apps/{UNROUTED}/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        flagged = {
            e["service"]: e["has_compiled_routing"]
            for e in client.get("/api/v1/apps", headers=admin_headers).json()["items"]
        }
        assert flagged[UNROUTED] is False
        probe = client.get(f"/api/v1/apps/{UNROUTED}/default/routing", headers=admin_headers)
        assert probe.status_code == 400
        assert probe.json()["code"] == "routing_not_compiled"

    def test_the_instance_summary_carries_the_flag(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        got = client.get(BASE, headers=admin_headers).json()
        assert got["has_compiled_routing"] is catalogue.descriptor(VRL).has_compiled_routing


HYPERDX_APPLICATION = {
    "metadata": {"name": "dfe-hyperdx-default-dfe-aws"},
    "spec": {
        "sources": [
            {"helm": {"valueFiles": ["$values/values/dfe-hyperdx-default-values.yaml"]}},
            {"ref": "values"},
        ]
    },
}
ARGO_SYNCED = HYPERDX_APPLICATION | {
    "status": {
        "sync": {"status": "Synced", "revision": "3f2a9c1"},
        "health": {"status": "Healthy"},
    }
}
ARGO_RELEASE_NAME_REFUSED = (
    'release name "dfe-transform-vector-umbrellavector-dfe-local-dfe-local": '
    "invalid release name ... the length must not be longer than 53"
)
ARGO_COMPARISON_ERROR = HYPERDX_APPLICATION | {
    "status": {
        "sync": {"status": "OutOfSync", "revision": "9b7e0d4"},
        "health": {"status": "Unknown"},
        "conditions": [
            {"type": "ComparisonError", "message": ARGO_RELEASE_NAME_REFUSED, "status": "True"}
        ],
    }
}


class TestArgoSync:
    """The status reads Argo CD's verdict on the instance's Application, and never fails on it."""

    @pytest.mark.parametrize(
        ("target", "answer", "sent", "expected"),
        [
            pytest.param(
                "kubernetes",
                (200, ARGO_SYNCED),
                1,
                {
                    "status": "Synced",
                    "revision": "3f2a9c1",
                    "health": {"status": "Healthy"},
                    "conditions": [],
                },
                id="synced-and-healthy",
            ),
            pytest.param(
                "kubernetes",
                (200, ARGO_COMPARISON_ERROR),
                1,
                {
                    "status": "OutOfSync",
                    "revision": "9b7e0d4",
                    "health": {"status": "Unknown"},
                    "conditions": [
                        {"type": "ComparisonError", "message": ARGO_RELEASE_NAME_REFUSED}
                    ],
                },
                id="comparison-error",
            ),
            pytest.param("kubernetes", (403, {"message": "forbidden"}), 1, None, id="forbidden"),
            pytest.param("kubernetes", (404, {"message": "gone"}), 1, None, id="not-found"),
            pytest.param(
                "kubernetes", httpx2.ReadTimeout("argo did not answer"), 1, None, id="timeout"
            ),
            pytest.param("docker", (200, ARGO_SYNCED), 0, None, id="off-kubernetes"),
        ],
    )
    def test_the_status_carries_argo_cds_verdict_or_none(
        self,
        client,
        app,
        admin_headers,
        tmp_path,
        monkeypatch,
        target,
        answer,
        sent,
        expected,
    ):
        _wire(app, tmp_path, target=target)
        account = tmp_path / "serviceaccount"
        account.mkdir()
        (account / "token").write_text("tkn\n", encoding="utf-8")
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
        seen: list[httpx2.Request] = []

        def respond(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            if isinstance(answer, Exception):
                raise answer
            code, body = answer
            return httpx2.Response(code, json={"items": [body]} if code == 200 else body)

        monkeypatch.setattr(argo_refresh, "_names", {})

        app.state.argo_transport = httpx2.MockTransport(respond)
        app.state.argo_service_account = account

        resp = client.get("/api/v1/apps/dfe-hyperdx/default/status", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        assert resp.json()["reporting"] is None
        assert resp.json()["sync"] == expected
        assert len(seen) == sent
        if sent:
            assert seen[0].method == "GET"
            assert seen[0].url.path == ("/apis/argoproj.io/v1alpha1/namespaces/argocd/applications")
            assert seen[0].headers["authorization"] == "Bearer tkn"

    def test_an_unreadable_ca_leaves_the_status_intact(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        _wire(app, tmp_path, target="kubernetes")
        account = tmp_path / "serviceaccount"
        account.mkdir()
        (account / "token").write_text("tkn\n", encoding="utf-8")
        (account / "ca.crt").write_text("not a certificate\n", encoding="utf-8")
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
        seen: list[httpx2.Request] = []
        app.state.argo_transport = httpx2.MockTransport(
            lambda request: seen.append(request) or httpx2.Response(200, json=ARGO_SYNCED)
        )
        app.state.argo_service_account = account

        resp = client.get("/api/v1/apps/dfe-hyperdx/default/status", headers=admin_headers)

        assert (resp.status_code, resp.json()["sync"], len(seen)) == (200, None, 0)

    def test_telemetry_that_cannot_be_read_still_carries_argo_cds_verdict(
        self, client, app, admin_headers, tmp_path, monkeypatch, refusing_clickhouse
    ):
        _wire(app, tmp_path, target="kubernetes")
        made = client.post(
            "/api/v1/apps/dfe-loader/instances", json={"instance": "main"}, headers=admin_headers
        )
        assert made.status_code in (200, 201), made.text
        account = tmp_path / "serviceaccount"
        account.mkdir()
        (account / "token").write_text("tkn\n", encoding="utf-8")
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
        monkeypatch.setattr(argo_refresh, "_names", {})
        loader = ARGO_SYNCED | {
            "metadata": {"name": "dfe-loader-main-dfe-aws"},
            "spec": {
                "sources": [
                    {"helm": {"valueFiles": ["$values/values/dfe-loader-main-values.yaml"]}},
                    {"ref": "values"},
                ]
            },
        }
        app.state.argo_transport = httpx2.MockTransport(
            lambda request: httpx2.Response(200, json={"items": [loader]})
        )
        app.state.argo_service_account = account
        budgets: list[float] = []
        bounded = ClickHouseManager.get_bounded_client

        def recorded(manager, budget_seconds):
            budgets.append(budget_seconds)
            return bounded(manager, budget_seconds)

        monkeypatch.setattr(ClickHouseManager, "get_bounded_client", recorded)
        resp = client.get("/api/v1/apps/dfe-loader/main/status", headers=admin_headers)

        assert resp.status_code == 200, resp.text
        # The interactive budget, not the data plane's 60 s.
        assert budgets == [1.0]
        body = resp.json()
        assert body["reporting"] is None
        assert body["sync"]["status"] == "Synced"
        assert "telemetry tables could not be read" in body["telemetry_unavailable"]
        assert "127.0.0.1" not in resp.text

    def test_a_read_that_keeps_failing_logs_once(
        self, client, app, admin_headers, tmp_path, monkeypatch, audit_events
    ):
        _wire(app, tmp_path, target="kubernetes")
        account = tmp_path / "serviceaccount"
        account.mkdir()
        (account / "token").write_text("tkn\n", encoding="utf-8")
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
        monkeypatch.setattr(argo_refresh, "_warned", {})
        app.state.argo_transport = httpx2.MockTransport(
            lambda request: httpx2.Response(403, json={"message": "forbidden"})
        )
        app.state.argo_service_account = account

        for _ in range(3):
            client.get("/api/v1/apps/dfe-hyperdx/default/status", headers=admin_headers)

        logged = [e for e in audit_events if e["event"] == "argo application read failed"]
        assert len(logged) == 1


class TestOptionalApps:
    """An app a deployment may run without, and the profiles it is offered in."""

    @pytest.fixture
    def optional_archiver(self, monkeypatch):
        """The archiver, made optional, so the shipped manifest stays the assertion."""
        replaced = replace(
            catalogue.descriptor("dfe-archiver"),
            profiles=frozenset({"scale", "mesh"}),
            default_in=frozenset(),
        )
        monkeypatch.setitem(catalogue.APP_CATALOGUE, "dfe-archiver", replaced)

    def test_a_core_app_is_deployed_wherever_it_may_be(self, client, app, admin_headers, tmp_path):
        # The core data path is what a DFE is, so nothing in it waits to be enabled.
        _wire(app, tmp_path)

        entry = next(
            e
            for e in client.get("/api/v1/apps?profile=slim", headers=admin_headers).json()["items"]
            if e["service"] == "dfe-loader"
        )

        assert entry["optional"] is False
        assert entry["default_in"] is None
        assert entry["offered"] is True

    def test_an_optional_app_reports_where_it_may_be_deployed_and_that_nothing_deploys_it(
        self, client, app, admin_headers, tmp_path, optional_archiver
    ):
        _wire(app, tmp_path)

        entry = next(
            e
            for e in client.get("/api/v1/apps", headers=admin_headers).json()["items"]
            if e["service"] == "dfe-archiver"
        )

        assert entry["optional"] is True
        assert entry["profiles"] == ["mesh", "scale"]
        assert entry["default_in"] == []

    def test_the_offer_is_judged_against_the_profile_the_caller_names(
        self, client, app, admin_headers, tmp_path, optional_archiver
    ):
        # The rule lives with the manifest, so the console renders an answer rather
        # than re-deriving one from the profile list.
        _wire(app, tmp_path)

        def offered(query: str) -> bool:
            listed = client.get(f"/api/v1/apps{query}", headers=admin_headers).json()["items"]
            return next(e for e in listed if e["service"] == "dfe-archiver")["offered"]

        assert offered("?profile=scale")
        assert not offered("?profile=slim")
        assert offered("")

    def test_a_caller_naming_no_profile_gets_this_deployments_own(
        self, client, app, admin_headers, tmp_path, optional_archiver
    ):
        # Otherwise the console lists an app this tier does not run, purely because
        # it did not know which tier it was looking at.
        _wire(app, tmp_path)
        app.state.settings.deployment.profile = "slim"

        listed = client.get("/api/v1/apps", headers=admin_headers).json()["items"]

        assert not next(e for e in listed if e["service"] == "dfe-archiver")["offered"]

    def test_a_named_profile_still_wins_over_the_deployments_own(
        self, client, app, admin_headers, tmp_path, optional_archiver
    ):
        _wire(app, tmp_path)
        app.state.settings.deployment.profile = "slim"

        listed = client.get("/api/v1/apps?profile=scale", headers=admin_headers).json()["items"]

        assert next(e for e in listed if e["service"] == "dfe-archiver")["offered"]

    def test_the_instance_summary_carries_them_too(
        self, client, app, admin_headers, tmp_path, optional_archiver
    ):
        _wire(app, tmp_path)
        client.post(
            "/api/v1/apps/dfe-archiver/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )

        got = client.get("/api/v1/apps/dfe-archiver/default", headers=admin_headers).json()

        assert got["optional"] is True
        assert got["profiles"] == ["mesh", "scale"]
        assert got["default_in"] == []


class TestLifecycle:
    def test_deploy_creates_the_overlay_and_lists_the_instance(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        resp = _deploy(client, admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True
        assert resp.json()["commit_sha"]

        doc = gc.get("helmvars", f"{VRL}-edge-values")
        assert doc["deploy"] == {"service": VRL, "instance": "edge"}
        # The thin chart's OTel dial. `env` is the deployment environment string
        # dfe-extras puts in its labels, so it must stay untouched.
        assert doc["otel"] == {"serviceName": f"{VRL}-edge"}
        assert "env" not in doc

        listed = client.get("/api/v1/apps", headers=admin_headers)
        by_service = {e["service"]: e for e in listed.json()["items"]}
        assert by_service[VRL]["instances"] == ["edge"]

    def test_deploying_twice_conflicts(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _deploy(client, admin_headers)
        assert resp.status_code == 409
        assert resp.json()["code"] == "already_exists"

    def test_unknown_app_is_404(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        resp = client.post(
            "/api/v1/apps/dfe-nonesuch/instances",
            json={"instance": "edge"},
            headers=admin_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "unknown_app"

    def test_history_pages_to_its_end_and_refuses_a_forged_token(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        gc.set_key(
            actor="alice",
            cls_name="helmvars",
            dotpath="keda.maxReplicaCount",
            name=f"{VRL}-edge-values",
            value=4,
        )
        whole = client.get(f"{BASE}/history", headers=admin_headers).json()
        paged = []
        token = ""
        for _ in whole["items"]:
            page = client.get(
                f"{BASE}/history?page_size=1&page_token={token}", headers=admin_headers
            ).json()
            paged.extend(entry["sha"] for entry in page["items"])
            token = page["next_page_token"]
            if token is None:
                break

        forged = client.get(f"{BASE}/history?page_token=forged", headers=admin_headers)

        assert len(whole["items"]) >= 2
        assert whole["next_page_token"] is None
        assert paged == [entry["sha"] for entry in whole["items"]]
        assert token is None
        assert forged.status_code == 400
        assert forged.json()["code"] == "invalid_page_token"

    def test_invalid_instance_name_is_400(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        resp = _deploy(client, admin_headers, instance="Not A Label")
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_instance"

    def test_a_source_bound_instance_needs_its_source(self, client, app, admin_headers, tmp_path):
        """The instance IS the source, so a name no source answers to is refused.

        Without this the deploy succeeds and the transform consumes a landing
        topic nothing ever writes to.
        """
        _wire(app, tmp_path)
        resp = client.post(
            f"/api/v1/apps/{VRL}/instances",
            json={"instance": "nosuchsource"},
            headers=admin_headers,
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "unknown_source"
        assert "nosuchsource" in resp.json()["detail"]

    def test_a_defined_source_deploys(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        assert _live_source(client, admin_headers, "realsource", {"engine": "vrl"})
        resp = client.post(
            f"/api/v1/apps/{VRL}/instances",
            json={"instance": "realsource"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text

    def test_an_app_that_is_not_source_bound_needs_no_source(
        self, client, app, admin_headers, tmp_path
    ):
        """The guard is per-app: a pool has no source binding to check."""
        _wire(app, tmp_path)
        resp = client.post(
            "/api/v1/apps/dfe-receiver/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text

    def test_undeploy_removes_the_overlay(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.delete(BASE, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert client.get(f"{BASE}/values", headers=admin_headers).status_code == 404

    def test_undeploying_what_is_not_deployed_is_404(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        resp = client.delete(BASE, headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_deployed"

    def test_viewer_cannot_deploy(self, client, app, viewer_headers, tmp_path):
        _wire(app, tmp_path)
        assert _deploy(client, viewer_headers).status_code == 403


class TestCommitPolicy:
    def test_controller_owned_replica_count_is_refused_on_create(
        self, client, app, admin_headers, tmp_path
    ):
        # The whole-document write path must apply the same per-path commit policy
        # the single-var helm route applies, or it becomes a way around it.
        _wire(app, tmp_path)
        resp = _deploy(client, admin_headers, values={"replicaCount": 5})
        assert resp.status_code == 403
        assert resp.json()["code"] == "policy_violation"

    def test_floating_image_tag_is_refused_on_create(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        resp = _deploy(client, admin_headers, values={"image.tag": "latest"})
        assert resp.status_code == 403
        assert resp.json()["code"] == "policy_violation"


class TestScaling:
    def test_read_and_write_the_dials(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)

        resp = client.put(
            f"{BASE}/scaling",
            json={"min_replicas": 2, "max_replicas": 20, "cpu_request": "500m"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True

        got = client.get(f"{BASE}/scaling", headers=admin_headers).json()
        assert got["supported"] is True
        assert got["min_replicas"] == 2
        assert got["max_replicas"] == 20
        assert got["cpu_request"] == "500m"

    def test_max_below_min_is_400(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.put(
            f"{BASE}/scaling", json={"min_replicas": 5, "max_replicas": 2}, headers=admin_headers
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_dial"

    def test_the_replica_ceiling_is_the_deployments(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        app.state.settings.deployment.max_replicas_ceiling = 30
        resp = client.put(f"{BASE}/scaling", json={"max_replicas": 31}, headers=admin_headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_dial"
        assert "30 ceiling" in resp.json()["detail"]
        resp = client.put(f"{BASE}/scaling", json={"max_replicas": 30}, headers=admin_headers)
        assert resp.status_code == 200, resp.text

    def test_dials_are_refused_off_kubernetes(self, client, app, admin_headers, tmp_path):
        # The instance is deployed first: a docker target refuses the source that
        # would derive one, which is a different refusal from the dials'.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        app.state.settings.deployment.target = "docker"
        resp = client.put(f"{BASE}/scaling", json={"max_replicas": 4}, headers=admin_headers)
        assert resp.status_code == 409
        assert resp.json()["code"] == "scaling_unsupported"

    def test_reading_dials_off_kubernetes_explains_rather_than_hides(
        self, client, app, admin_headers, tmp_path
    ):
        # The dials must render disabled with a reason, not vanish from the UI.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        app.state.settings.deployment.target = "docker"
        got = client.get(f"{BASE}/scaling", headers=admin_headers).json()
        assert got["supported"] is False
        assert got["deploy_target"] == "docker"
        assert "docker" in got["reason"]

    def test_unknown_target_refuses_by_default(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path, target="unknown")
        _deploy(client, admin_headers)
        got = client.get(f"{BASE}/scaling", headers=admin_headers).json()
        assert got["supported"] is False

    def test_replica_count_round_trips_with_keda_off(self, client, app, admin_headers, tmp_path):
        # Without this dial a deployment with KEDA disabled has no settable count.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.put(
            f"{BASE}/scaling",
            json={"keda_enabled": False, "replica_count": 3},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        got = client.get(f"{BASE}/scaling", headers=admin_headers).json()
        assert got["keda_enabled"] is False
        assert got["replica_count"] == 3

    def test_replica_count_while_keda_is_on_is_400(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        client.put(f"{BASE}/scaling", json={"keda_enabled": True}, headers=admin_headers)
        resp = client.put(f"{BASE}/scaling", json={"replica_count": 3}, headers=admin_headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_dial"
        assert "KEDA is enabled" in resp.json()["detail"]

    def test_a_count_with_the_keda_flag_unset_is_400(self, client, app, admin_headers, tmp_path):
        # The transform's chart runs KEDA unless the overlay turns it off, which is the
        # same reading the commit policy applies to the overlay the dial writes.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.put(f"{BASE}/scaling", json={"replica_count": 3}, headers=admin_headers)
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_dial"

    def test_a_dial_write_passes_over_a_count_the_overlay_already_carries(
        self, client, app, admin_headers, tmp_path
    ):
        # The overlay breaks the KEDA rule already. A CPU dial is not the write that did.
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        name = f"{VRL}-edge-values"
        stored = gc.get("helmvars", name)
        stored["replicaCount"] = 2
        gc.put("helmvars", name, stored, "tester")
        resp = client.put(f"{BASE}/scaling", json={"cpu_request": "500m"}, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert gc.get("helmvars", name)["resources"]["requests"]["cpu"] == "500m"

    def test_a_dial_write_passes_over_a_locked_image_tag_it_keeps(
        self, client, app, api_settings, admin_headers, tmp_path
    ):
        # The overlay is written whole, and the image lock binds only a write that changes the tag.
        from tests.unit.test_api.test_governed_ops import _scoped_headers

        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        name = f"{VRL}-edge-values"
        stored = gc.get("helmvars", name)
        stored["image"] = {"tag": "1.2.3"}
        gc.put("helmvars", name, stored, "tester")
        client.post(
            "/api/v1/governance/admin/policies",
            json={"name": "lock", "protected": ["helmvars:*:image.*"]},
            headers=admin_headers,
        )
        writer = _scoped_headers(
            app,
            api_settings,
            username="dialwriter",
            role="dial-writer",
            permissions=["helmvars:read", "helmvars:write"],
        )
        resp = client.put(f"{BASE}/scaling", json={"cpu_request": "500m"}, headers=writer)
        assert resp.status_code == 200, resp.text
        written = gc.get("helmvars", name)
        assert written["resources"]["requests"]["cpu"] == "500m"
        assert written["image"] == {"tag": "1.2.3"}

    def test_a_negative_replica_count_is_400(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.put(f"{BASE}/scaling", json={"replica_count": -1}, headers=admin_headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_dial"


class TestFiles:
    def test_write_read_list_delete(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        path = f"{BASE}/files/transforms/000_parse.vrl"

        resp = client.put(path, json={"content": VRL_SOURCE}, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True
        # dfe-transform-vrl compiles VRL at startup, so a write needs a pod roll.
        assert resp.json()["reload"] == "roll"

        got = client.get(path, headers=admin_headers).json()
        assert got["content"] == VRL_SOURCE
        assert got["language"] == "vrl"

        listed = client.get(f"{BASE}/files/transforms", headers=admin_headers).json()["items"]
        assert [f["name"] for f in listed] == ["000_parse.vrl"]

        assert client.delete(path, headers=admin_headers).status_code == 200
        assert client.get(f"{BASE}/files/transforms", headers=admin_headers).json()["items"] == []

    @pytest.mark.parametrize(
        ("allow", "status"), [(False, 400), (True, 200)], ids=["refused_by_default", "allowed"]
    )
    def test_a_transform_calling_get_env_var_is_refused_unless_allowed(
        self, client, app, admin_headers, tmp_path, allow, status
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        app.state.settings.transform_validation.allow_host_functions = allow
        path = f"{BASE}/files/transforms/000_parse.vrl"

        resp = client.put(
            path, json={"content": '.k = get_env_var!("KAFKA_PASSWORD")'}, headers=admin_headers
        )

        assert resp.status_code == status, resp.text
        if status == 400:
            detail = resp.json()
            assert detail["code"] == "invalid_transform"
            assert "line 1: get_env_var()" in detail["detail"]
            assert (
                client.get(f"{BASE}/files/transforms", headers=admin_headers).json()["items"] == []
            )

    def test_rewriting_identical_content_is_not_a_change(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        path = f"{BASE}/files/transforms/000_parse.vrl"
        client.put(path, json={"content": VRL_SOURCE}, headers=admin_headers)
        resp = client.put(path, json={"content": VRL_SOURCE}, headers=admin_headers)
        assert resp.json()["changed"] is False

    def test_a_second_table_under_one_name_is_409_naming_both(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        first = client.put(
            f"{BASE}/files/enrichment/geo.csv", json={"content": "ip,cc\n"}, headers=admin_headers
        )
        assert first.status_code == 200, first.text

        resp = client.put(
            f"{BASE}/files/enrichment/geo.json", json={"content": "{}\n"}, headers=admin_headers
        )

        assert resp.status_code == 409
        assert resp.json()["code"] == "table_name_taken"
        assert resp.json()["files"] == ["geo.csv", "geo.json"]

    def test_wrong_extension_is_400(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.put(
            f"{BASE}/files/transforms/notes.txt", json={"content": "x"}, headers=admin_headers
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_filename"

    def test_missing_file_is_404(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.get(f"{BASE}/files/transforms/nope.vrl", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "no_such_file"

    def test_app_without_a_file_set_is_404(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        client.post(
            "/api/v1/apps/dfe-transform-elastic/instances",
            json={"instance": "edge"},
            headers=admin_headers,
        )
        resp = client.get(
            "/api/v1/apps/dfe-transform-elastic/edge/files/transforms", headers=admin_headers
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "unknown_file_set"

    def test_vector_reports_a_hot_reload(self, client, app, admin_headers, tmp_path):
        # The supervisor watches the transform files and SIGHUPs Vector when only
        # those changed, so a content edit takes effect without a pod roll.
        _wire(app, tmp_path)
        _live_source(client, admin_headers, "edge", {"engine": "vector"})
        client.post(
            "/api/v1/apps/dfe-transform-vector/instances",
            json={"instance": "edge"},
            headers=admin_headers,
        )
        resp = client.put(
            "/api/v1/apps/dfe-transform-vector/edge/files/transforms/enrich.yaml",
            json={"content": "type: remap\nsource: |\n  .a = 1\n"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["reload"] == "hot"

    def test_a_file_over_the_object_cap_is_413_and_never_committed(
        self, client, app, admin_headers, tmp_path
    ):
        # The overlay is committed to the deploy repo, so an oversized file would
        # stay in its history after the file itself was deleted.
        _wire(app, tmp_path)
        app.state.settings.repository.max_object_bytes = 64
        _deploy(client, admin_headers)
        path = f"{BASE}/files/transforms/000_parse.vrl"

        resp = client.put(path, json={"content": "." * 65}, headers=admin_headers)

        assert resp.status_code == 413, resp.text
        assert resp.json()["code"] == "payload_too_large"
        assert client.get(path, headers=admin_headers).status_code == 404

    def test_a_declared_length_past_the_bound_is_refused_unread(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        app.state.settings.repository.max_object_bytes = 64
        _deploy(client, admin_headers)

        resp = client.put(
            f"{BASE}/files/transforms/000_parse.vrl",
            content=iter([b'{"content": "x"}']),
            headers={**admin_headers, "content-type": "application/json", "content-length": "9999"},
        )

        assert resp.status_code == 413, resp.text
        assert resp.json()["code"] == "payload_too_large"

    def test_a_file_at_the_cap_is_accepted_however_it_is_escaped(
        self, client, app, admin_headers, tmp_path
    ):
        # Every character here doubles on the wire, so the body is twice the cap.
        _wire(app, tmp_path)
        app.state.settings.repository.max_object_bytes = 64
        _deploy(client, admin_headers)
        content = '"\n' * 32

        resp = client.put(
            f"{BASE}/files/transforms/000_parse.vrl",
            json={"content": content},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        got = client.get(f"{BASE}/files/transforms/000_parse.vrl", headers=admin_headers)
        assert got.json()["content"] == content

    def test_a_body_that_is_not_a_file_write_is_422(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)

        resp = client.put(
            f"{BASE}/files/transforms/000_parse.vrl", json={"text": "x"}, headers=admin_headers
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["errors"][0]["field"] == "content"

    def test_viewer_cannot_write_a_file(self, client, app, admin_headers, viewer_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.put(
            f"{BASE}/files/transforms/000_parse.vrl",
            json={"content": VRL_SOURCE},
            headers=viewer_headers,
        )
        assert resp.status_code == 403


class TestAdversarialRegressions:
    """Router-level cover for the defects an adversarial review turned up."""

    @pytest.mark.parametrize("bad", ["\x00", "\x0c"])
    def test_control_characters_in_content_are_400(self, client, app, admin_headers, tmp_path, bad):
        # A control character produces an overlay the emitter writes and the parser
        # then refuses, so the instance is left unreadable and unrepairable.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.put(
            f"{BASE}/files/transforms/000_parse.vrl",
            json={"content": f".a = 1{bad}\n"},
            headers=admin_headers,
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_content"

    @pytest.mark.parametrize(
        "values",
        [
            {"image": {"tag": "latest"}},
            {"replicaCount": 5},
            {"keda": {"enabled": True}, "image": {"tag": "latest"}},
        ],
        ids=["nested-image-tag", "nested-replica-count", "nested-among-legal-values"],
    )
    def test_nested_values_cannot_walk_past_the_commit_policy(
        self, client, app, admin_headers, tmp_path, values
    ):
        # The policy runs over the FLATTENED document: checking only the request keys
        # lets a caller nest the offending leaf one level down and out of sight.
        _wire(app, tmp_path)
        resp = _deploy(client, admin_headers, values=values)
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "policy_violation"

    def test_a_long_instance_name_deploys_and_undeploys(self, client, app, admin_headers, tmp_path):
        # A service plus a legal 40-character instance overruns the 50-character
        # commit subject on its own, so the scope has to be trimmed before it does.
        _wire(app, tmp_path)
        service = "dfe-transform-vector"
        instance = "customer-alpha-primary"
        _live_source(client, admin_headers, instance, {"engine": "vector"})
        created = client.post(
            f"/api/v1/apps/{service}/instances",
            json={"instance": instance, "values": {}},
            headers=admin_headers,
        )
        assert created.status_code == 200, created.text
        assert created.json()["commit_sha"]

        # Undeploy carried a tighter budget than create, so it failed on names that
        # created cleanly - leaving an instance that could not be removed.
        removed = client.delete(f"/api/v1/apps/{service}/{instance}", headers=admin_headers)
        assert removed.status_code == 200, removed.text
        assert (
            client.get(
                f"/api/v1/apps/{service}/{instance}/values", headers=admin_headers
            ).status_code
            == 404
        )

    def test_the_longest_legal_instance_name_deploys(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        service = "dfe-transform-vector"
        # The source-name cap is this same 40, so the longest legal instance is
        # still a nameable source.
        instance = "c" * 40
        _live_source(client, admin_headers, instance, {"engine": "vector"})
        created = client.post(
            f"/api/v1/apps/{service}/instances",
            json={"instance": instance, "values": {}},
            headers=admin_headers,
        )
        assert created.status_code == 200, created.text
        assert (
            client.delete(f"/api/v1/apps/{service}/{instance}", headers=admin_headers).status_code
            == 200
        )

    def test_a_40_character_elastic_instance_deploys_on_kubernetes(
        self, client, app, admin_headers, tmp_path
    ):
        # The longest service name, so the longest Application name: past Helm's
        # 53-character release cap, which the layer2-apps ApplicationSet bounds.
        from dfe_engine.api.deps import _registries
        from dfe_engine.source.registry import SourceRegistry

        gc = _wire(app, tmp_path)
        # Only a registry writing to the deploy repo runs the source save gate.
        _registries["source"] = SourceRegistry(crud=gc)
        service = "dfe-transform-elastic"
        instance = "customer-alpha-primary-ingest-0123456789"
        assert len(instance) == 40
        assert _live_source(client, admin_headers, instance, {"engine": "elastic"})
        created = client.post(
            f"/api/v1/apps/{service}/instances",
            json={"instance": instance, "values": {}},
            headers=admin_headers,
        )
        assert created.status_code == 200, created.text
        assert f"{service}-{instance}-values" in gc.list("helmvars")

    def test_a_scale_pool_app_refuses_a_second_instance(self, client, app, admin_headers, tmp_path):
        # dfe-loader's chart names its objects from the component alone, so a second
        # config renders the same names and the two Applications fight under self-heal.
        _wire(app, tmp_path)
        first = client.post(
            "/api/v1/apps/dfe-loader/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        assert first.status_code == 200, first.text
        second = client.post(
            "/api/v1/apps/dfe-loader/instances",
            json={"instance": "spare"},
            headers=admin_headers,
        )
        assert second.status_code == 409
        assert second.json()["code"] == "single_instance_app"

    def test_a_per_config_app_accepts_a_second_instance(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        for instance in ("alpha", "beta"):
            assert _deploy(client, admin_headers, instance).status_code == 200

        # dfe-extras names its objects {project}-{component}, so the component must
        # carry the instance or the two deployments' objects collide.
        alpha = gc.get("helmvars", f"{VRL}-alpha-values")
        beta = gc.get("helmvars", f"{VRL}-beta-values")
        assert alpha["component"] == "transform-vrl-alpha"
        assert beta["component"] == "transform-vrl-beta"

        listed = client.get("/api/v1/apps", headers=admin_headers).json()["items"]
        by_service = {e["service"]: e for e in listed}
        assert by_service[VRL]["instances"] == ["alpha", "beta"]

    def test_a_fetcher_instance_carries_its_deployed_source_stanza(
        self, client, app, admin_headers, tmp_path
    ):

        gc = _wire(app, tmp_path)
        assert _define_fetcher_source(client, admin_headers, "alpha").status_code == 201
        mark_deployed(client.app.state.settings, "alpha")

        resp = client.post(
            "/api/v1/apps/dfe-fetcher/instances",
            json={"instance": "alpha"},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text
        alpha = gc.get("helmvars", "dfe-fetcher-alpha-values")
        assert alpha["component"] == "fetcher-alpha"
        assert alpha["config"]["instance_id"] == "alpha"
        assert alpha["config"]["sources"]["crates_io"] == {
            "enabled": True,
            "topic": "alpha",
            "crates": ["dfe-fetcher"],
        }
        listed = client.get("/api/v1/apps", headers=admin_headers).json()["items"]
        by_service = {e["service"]: e for e in listed}
        assert by_service["dfe-fetcher"]["instances"] == ["alpha"]
        assert by_service["dfe-fetcher"]["routing_scope"] == "instance"
        assert "crates_io" in by_service["dfe-fetcher"]["source_types"]

    def test_a_fetcher_instance_for_an_undeployed_source_is_refused(
        self, client, app, admin_headers, tmp_path
    ):
        # The reconcile would remove it on the next source write anyway.
        _wire(app, tmp_path)
        assert _define_fetcher_source(client, admin_headers, "alpha").status_code == 201
        resp = client.post(
            "/api/v1/apps/dfe-fetcher/instances",
            json={"instance": "alpha"},
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "source_not_live"

    def test_a_fetcher_instance_for_a_receiver_source_is_refused(
        self, client, app, admin_headers, tmp_path
    ):

        _wire(app, tmp_path)
        _define_source(client, admin_headers, "pushed")
        mark_deployed(client.app.state.settings, "pushed")
        resp = client.post(
            "/api/v1/apps/dfe-fetcher/instances",
            json={"instance": "pushed"},
            headers=admin_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "routing_not_applicable"

    def test_a_scale_pool_overlay_leaves_the_component_alone(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        client.post(
            "/api/v1/apps/dfe-loader/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        assert "component" not in gc.get("helmvars", "dfe-loader-default-values")


class TestNotDeployed:
    @pytest.mark.parametrize("suffix", ["/values", "/scaling", "/files/transforms"])
    def test_reads_against_an_undeployed_instance_are_404(
        self, client, app, admin_headers, tmp_path, suffix
    ):
        _wire(app, tmp_path)
        resp = client.get(f"{BASE}{suffix}", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_deployed"


class TestRouting:
    """Source-derived routing reaching the overlay Argo actually applies."""

    RECEIVER = "/api/v1/apps/dfe-receiver/default"

    def _deployed(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        client.post(
            "/api/v1/apps/dfe-receiver/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        return gc

    def test_a_fresh_overlay_reports_absent_routing(self, client, app, admin_headers, tmp_path):
        # The regression this guards: a receiver running on built-in defaults
        # while every source rule ever defined is ignored.
        self._deployed(client, app, admin_headers, tmp_path)
        resp = client.get(f"{self.RECEIVER}/routing", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["absent"] is True
        assert body["drift"] is True
        assert body["compiler"] == "receiver"
        assert body["values_paths"] == {
            "routing": "config.routing",
            "rules": "config.rules",
            "ingest_bindings": "config.ingest_bindings",
            "destinations": "config.destinations",
            "server_auth": "config.server.auth",
            "grpc_auth": "config.grpc.auth",
            "otlp_auth": "config.otlp.auth",
            "splunk_hec_auth": "config.splunk_hec.auth",
            "prometheus_rw_auth": "config.prometheus_rw.auth",
            "server_acknowledgements": "config.server.acknowledgements.enabled",
            "otlp_acknowledgements": "config.otlp.acknowledgements.enabled",
            "wec_enabled": "config.wec.enabled",
            "wec_listeners": "config.wec.listeners",
            "wec_store": "config.wec.bookmarks.store",
            "wec_deployment": "config.wec.bookmarks.deployment",
        }

    def test_sync_writes_the_block_and_commits(self, client, app, admin_headers, tmp_path):
        gc = self._deployed(client, app, admin_headers, tmp_path)
        resp = client.post(f"{self.RECEIVER}/routing/sync", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True
        assert resp.json()["commit_sha"]

        doc = gc.get("helmvars", "dfe-receiver-default-values")
        # No org is named as the deployment's own, so a record naming none is held unassigned.
        assert doc["config"]["routing"]["default_org_id"] == "unassigned"
        # Every block lands: the rules that label a record, the orgs each
        # credential may write, and the set that says where a labelled one goes.
        assert doc["config"]["rules"]["targets"] == ["_source", "_org_id"]
        assert doc["config"]["ingest_bindings"] == {"credentials": {}}
        assert doc["config"]["destinations"]["default"] == "kafka"

    def test_after_sync_there_is_no_drift(self, client, app, admin_headers, tmp_path):
        self._deployed(client, app, admin_headers, tmp_path)
        client.post(f"{self.RECEIVER}/routing/sync", headers=admin_headers)
        body = client.get(f"{self.RECEIVER}/routing", headers=admin_headers).json()
        assert (body["drift"], body["absent"]) == (False, False)

    def test_syncing_twice_is_not_a_second_commit(self, client, app, admin_headers, tmp_path):
        self._deployed(client, app, admin_headers, tmp_path)
        client.post(f"{self.RECEIVER}/routing/sync", headers=admin_headers)
        second = client.post(f"{self.RECEIVER}/routing/sync", headers=admin_headers)
        assert second.json()["changed"] is False

    def test_an_app_without_derived_routing_is_400(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        client.post(
            f"/api/v1/apps/{UNROUTED}/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        resp = client.get(f"/api/v1/apps/{UNROUTED}/default/routing", headers=admin_headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "routing_not_compiled"

    def test_a_viewer_cannot_sync(self, client, app, admin_headers, viewer_headers, tmp_path):
        self._deployed(client, app, admin_headers, tmp_path)
        resp = client.post(f"{self.RECEIVER}/routing/sync", headers=viewer_headers)
        assert resp.status_code == 403


class TestOptimisticConcurrency:
    """The etag a read hands out, and the If-Match write it makes possible.

    The etag is the deploy repo's HEAD, which is what the gitcrud guard compares
    against. An instance's own newest commit would go stale as soon as anything
    else in the repo was written and refuse a caller who raced nobody.
    """

    STALE = "0" * 40

    def _conflicted(self, resp):
        """Assert the shaped 409, and hand back the revision to retry against."""
        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["code"] == "conflict"
        # head is what the caller re-reads against, so a conflict is recoverable
        # without a second round trip.
        return body["head"]

    def test_every_read_that_backs_a_write_carries_the_head(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        client.put(
            f"{BASE}/files/transforms/000_parse.vrl",
            json={"content": VRL_SOURCE},
            headers=admin_headers,
        )
        head = gc.head_revision()
        assert head

        for path in (
            f"{BASE}/values",
            f"{BASE}/scaling",
            f"{BASE}/files/transforms/000_parse.vrl",
        ):
            got = client.get(path, headers=admin_headers)
            assert got.status_code == 200, got.text
            assert got.json()["etag"] == head, path

    def test_the_routing_read_carries_the_head(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        client.post(
            "/api/v1/apps/dfe-receiver/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        got = client.get("/api/v1/apps/dfe-receiver/default/routing", headers=admin_headers)
        assert got.status_code == 200, got.text
        assert got.json()["etag"] == gc.head_revision()

    def test_the_overlay_is_nested_under_values(self, client, app, admin_headers, tmp_path):
        # The document's keys are the chart's, so the revision cannot sit beside
        # them without risking a collision with a chart value called etag.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        body = client.get(f"{BASE}/values", headers=admin_headers).json()
        assert body["values"]["deploy"] == {"service": VRL, "instance": "edge"}

    def test_the_etag_moves_with_every_commit(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        first = client.get(f"{BASE}/scaling", headers=admin_headers).json()["etag"]
        client.put(f"{BASE}/scaling", json={"min_replicas": 3}, headers=admin_headers)
        second = client.get(f"{BASE}/scaling", headers=admin_headers).json()["etag"]
        assert first != second

    def test_a_read_etag_writes_and_the_reused_one_then_conflicts(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        etag = client.get(f"{BASE}/scaling", headers=admin_headers).json()["etag"]

        fresh = client.put(
            f"{BASE}/scaling",
            json={"min_replicas": 2},
            headers={**admin_headers, "If-Match": etag},
        )
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["changed"] is True

        # The same etag a second time is exactly the stale-tab case.
        stale = client.put(
            f"{BASE}/scaling",
            json={"min_replicas": 4},
            headers={**admin_headers, "If-Match": etag},
        )
        head = self._conflicted(stale)
        assert head == fresh.json()["commit_sha"]

    def test_copy_refuses_a_stale_write(self, client, app, admin_headers, tmp_path):
        # A whole-file-set rewrite, so last-write-wins here costs authored content.
        _wire(app, tmp_path)
        _deploy(client, admin_headers, instance="edge")
        _deploy(client, admin_headers, instance="other")
        client.put(
            f"{BASE}/files/transforms/000_parse.vrl",
            json={"content": VRL_SOURCE},
            headers=admin_headers,
        )
        path = f"{BASE}/files/transforms/copy"

        stale = client.post(
            path,
            json={"target_instance": "other"},
            headers={**admin_headers, "If-Match": self.STALE},
        )
        head = self._conflicted(stale)

        fresh = client.post(
            path,
            json={"target_instance": "other"},
            headers={**admin_headers, "If-Match": head},
        )
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["copied"] == ["000_parse.vrl"]

    def test_relink_refuses_a_stale_write(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        created = client.post(
            "/api/v1/library",
            json={"name": "parse-syslog", "kind": "vrl", "content": VRL_SOURCE},
            headers=admin_headers,
        )
        assert created.status_code == 200, created.text
        linked = client.post(
            f"{BASE}/files/transforms/link",
            json={"name": "000_parse.vrl", "artifact": "parse-syslog"},
            headers=admin_headers,
        )
        assert linked.status_code == 200, linked.text
        # The link has to be behind before a relink writes anything: a relink that
        # moves nothing never reaches the commit, so it has no revision to guard.
        published = client.post(
            "/api/v1/library/parse-syslog/versions",
            json={"content": VRL_SOURCE + "\n.extra = true\n"},
            headers=admin_headers,
        )
        assert published.status_code == 200, published.text

        path = f"{BASE}/files/transforms/relink"
        stale = client.post(path, headers={**admin_headers, "If-Match": self.STALE})
        head = self._conflicted(stale)

        fresh = client.post(path, headers={**admin_headers, "If-Match": head})
        assert fresh.status_code == 200, fresh.text
        assert [link["name"] for link in fresh.json()["relinked"]] == ["000_parse.vrl"]

    def test_deleting_a_file_refuses_a_stale_write(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        path = f"{BASE}/files/transforms/000_parse.vrl"
        client.put(path, json={"content": VRL_SOURCE}, headers=admin_headers)

        stale = client.delete(path, headers={**admin_headers, "If-Match": self.STALE})
        head = self._conflicted(stale)

        fresh = client.delete(path, headers={**admin_headers, "If-Match": head})
        assert fresh.status_code == 200, fresh.text

    def test_deploying_refuses_a_stale_write(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        # Something has to be committed first: an empty deploy repo has no
        # revision, so there is nothing a base revision can be stale against.
        _deploy(client, admin_headers, instance="other")
        _live_source(client, admin_headers, "edge", {"engine": "vrl"})

        resp = client.post(
            f"/api/v1/apps/{VRL}/instances",
            json={"instance": "edge"},
            headers={**admin_headers, "If-Match": self.STALE},
        )
        head = self._conflicted(resp)

        fresh = client.post(
            f"/api/v1/apps/{VRL}/instances",
            json={"instance": "edge"},
            headers={**admin_headers, "If-Match": head},
        )
        assert fresh.status_code == 200, fresh.text

    def test_undeploying_refuses_a_stale_write(self, client, app, admin_headers, tmp_path):
        # A delete takes the guard too: removing an overlay somebody edited since
        # you read it destroys their change as thoroughly as overwriting it.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)

        stale = client.delete(BASE, headers={**admin_headers, "If-Match": self.STALE})
        head = self._conflicted(stale)
        assert client.get(f"{BASE}/values", headers=admin_headers).status_code == 200

        fresh = client.delete(BASE, headers={**admin_headers, "If-Match": head})
        assert fresh.status_code == 200, fresh.text
        assert client.get(f"{BASE}/values", headers=admin_headers).status_code == 404

    def test_a_write_without_if_match_still_lands(self, client, app, admin_headers, tmp_path):
        # The header is opt-in: a caller that does not send one is unguarded, not
        # refused, so every existing client keeps working.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = client.put(f"{BASE}/scaling", json={"min_replicas": 2}, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True


class TestDryRun:
    """Running an authored file over sampled events, and the gates on doing it."""

    @staticmethod
    def _sampler(app, lines: list[str] | None = None) -> dict:
        """A stand-in sampler returning what Sampler.run really returns: a dict.

        Returns the orgs each step was held to, keyed ``checked`` and ``ran``.
        """
        held: dict = {}

        class _Sampler:
            def resolve_or_raise(self, req, registry):
                return None

            def check_org_scope(self, req, ch, registry, org_ids):
                held["checked"] = org_ids

            async def run(self, req, ch, registry, *, org_ids=None):
                held["ran"] = org_ids
                sample_lines = lines if lines is not None else ['{"message": "hi"}']
                return SampleResult(
                    mode=req.mode,
                    backend=req.backend,
                    source=req.source,
                    count=len(sample_lines),
                    lines=sample_lines,
                ).model_dump()

        app.state.sampler = _Sampler()
        return held

    def _deployed(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        client.put(
            f"{BASE}/files/transforms/000.vrl",
            json={"content": VRL_SOURCE},
            headers=admin_headers,
        )
        return gc

    def test_disabled_by_default_and_says_so(self, client, app, admin_headers, tmp_path):
        self._deployed(client, app, admin_headers, tmp_path)
        self._sampler(app)
        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "disabled"
        assert body["events"] == []

    def test_an_absent_backend_reports_unavailable_never_a_pass(
        self, client, app, admin_headers, tmp_path
    ):
        self._deployed(client, app, admin_headers, tmp_path)
        self._sampler(app)
        app.state.settings.transform_validation.dry_run = True
        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "unavailable"

    def test_it_samples_the_instances_own_source_by_default(
        self, client, app, admin_headers, tmp_path
    ):
        self._deployed(client, app, admin_headers, tmp_path)
        self._sampler(app, ['{"a": 1}', '{"a": 2}'])
        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl"},
            headers=admin_headers,
        )
        body = resp.json()
        assert body["source"] == "edge"
        assert body["sampled"] == 2

    def test_unsaved_content_runs_without_being_committed(
        self, client, app, admin_headers, tmp_path
    ):
        gc = self._deployed(client, app, admin_headers, tmp_path)
        self._sampler(app)
        before = gc.get("helmvars", f"{VRL}-edge-values")
        client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl", "content": ".completely = different\n"},
            headers=admin_headers,
        )
        assert gc.get("helmvars", f"{VRL}-edge-values") == before

    def test_a_missing_file_is_404(self, client, app, admin_headers, tmp_path):
        self._deployed(client, app, admin_headers, tmp_path)
        self._sampler(app)
        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "nope.vrl"},
            headers=admin_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "no_such_file"

    def test_the_event_ceiling_is_the_deployments(self, client, app, admin_headers, tmp_path):
        self._deployed(client, app, admin_headers, tmp_path)
        self._sampler(app)
        app.state.settings.transform_validation.dry_run_max_events = 20
        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl", "limit": 21},
            headers=admin_headers,
        )
        assert resp.status_code == 422
        assert "20-event ceiling" in resp.json()["detail"]

    def test_the_event_ceiling_is_enforced_at_the_edge(self, client, app, admin_headers, tmp_path):
        self._deployed(client, app, admin_headers, tmp_path)
        self._sampler(app)
        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl", "limit": 5000},
            headers=admin_headers,
        )
        assert resp.status_code == 422

    def test_a_viewer_holding_sampler_read_still_cannot_execute(
        self, client, app, admin_headers, viewer_headers, tmp_path
    ):
        # data_viewer has sampler:read but not dryrun:execute - reading source data
        # is not the same privilege as running code over it.
        self._deployed(client, app, admin_headers, tmp_path)
        self._sampler(app)
        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl"},
            headers=viewer_headers,
        )
        assert resp.status_code == 403

    def test_an_operator_holding_both_grants_may_execute(
        self, client, app, admin_headers, operator_headers, tmp_path
    ):
        # A dry run needs dryrun:execute (infra_admin) AND sampler:read
        # (data_analyst). The operator resolves both, so both gates pass.
        self._deployed(client, app, admin_headers, tmp_path)
        held = self._sampler(app)
        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl"},
            headers=operator_headers,
        )
        assert resp.status_code == 200, resp.text
        assert held == {"ran": None}

    def test_a_caller_without_a_platform_grant_samples_only_its_own_orgs(
        self, client, app, admin_headers, api_settings, tmp_path
    ):
        # sampler:read comes only from org_viewer, so the dry run's sample is held
        # to the caller's orgs as POST /sample holds it.
        self._deployed(client, app, admin_headers, tmp_path)
        held = self._sampler(app)
        app.state.role_config.roles["dry-runner"] = RoleDefinition(
            description="runs authored code only", permissions=["dryrun:execute"]
        )
        app.state.org_registry.create("test_org", org_ids=["test_org"])
        app.state.group_store.create("dry-runners", roles=["dry-runner", "org_viewer"])
        app.state.group_store.update("dry-runners", org_ids=["test_org"])
        app.state.account_store.create("runner", "runner-password", groups=["dry-runners"])
        app.state.group_store.add_member("dry-runners", "runner")
        token = session_token(app, api_settings, {"sub": "runner"})

        resp = client.post(
            f"{BASE}/files/transforms/dry-run",
            json={"name": "000.vrl"},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 200, resp.text
        assert held == {"checked": ["test_org"], "ran": ["test_org"]}


_DAY = 86_400


@pytest.mark.parametrize(
    ("bucket_seconds", "retention_seconds", "window_seconds", "expected"),
    [
        (0, 90 * _DAY, 3600, (3600, 0)),
        (0, 90 * _DAY, 0, (90 * _DAY, 0)),
        (0, 90 * _DAY, 365 * _DAY, (90 * _DAY, 0)),
        (0, None, 0, (36_500 * _DAY, 0)),
        (0, 90 * _DAY, 5, (60, 0)),
        (60, 90 * _DAY, 30 * _DAY, (7 * _DAY, 60)),
        (60, 2 * _DAY, 0, (2 * _DAY, 60)),
        (5, None, 3600, (3600, 10)),
        (7200, None, 3600, (3600, 3600)),
        (-1, None, 3600, (3600, 10)),
    ],
    ids=[
        "whole-hour",
        "whole-retention",
        "whole-past-retention",
        "whole-no-ttl",
        "whole-under-a-minute",
        "bucketed-past-a-week",
        "bucketed-retention-under-a-week",
        "bucket-under-ten-seconds",
        "bucket-past-the-window",
        "negative-bucket",
    ],
)
def test_a_series_read_is_bounded_by_what_the_gauge_table_holds(
    bucket_seconds, retention_seconds, window_seconds, expected
):
    from dfe_engine.api.v1.apps import _series_window

    window = _series_window(
        bucket_seconds=bucket_seconds,
        retention_seconds=retention_seconds,
        window_seconds=window_seconds,
    )

    assert window == expected


@pytest.mark.parametrize(
    ("service", "process", "expected"),
    [
        ("dfe-engine", None, "dfe-engine"),
        ("dfe-engine", "dfe-hunt-runner", "dfe-hunt-runner"),
        ("dfe-loader", None, "dfe-loader"),
    ],
    ids=["engine-api", "engine-hunt-runner", "other-app"],
)
def test_a_process_reads_under_its_own_telemetry_name(service, process, expected):
    from dfe_engine.api.v1.apps import _telemetry_name
    from dfe_engine.appmgmt import instances
    from dfe_engine.settings import DFESettings

    app = instances.instance_of(service, "default")

    assert _telemetry_name(app=app, process=process, settings=DFESettings(env="dev")) == expected


def test_a_shared_container_s_instance_reads_under_the_app_name():
    from dfe_engine.api.v1.apps import _telemetry_name
    from dfe_engine.appmgmt import instances
    from dfe_engine.settings import DFESettings

    app = instances.instance_of("dfe-fetcher", "adsb-tracks")
    docker = DFESettings(env="dev", deployment={"target": "docker"})
    kubernetes = DFESettings(env="dev", deployment={"target": "kubernetes"})

    assert _telemetry_name(app=app, process=None, settings=docker) == "dfe-fetcher"
    assert _telemetry_name(app=app, process=None, settings=kubernetes) == "dfe-fetcher-adsb-tracks"


@pytest.mark.parametrize(
    ("service", "process"),
    [
        ("dfe-loader", "dfe-hunt-runner"),
        ("dfe-engine", "hunt-runner"),
        ("dfe-engine", ""),
    ],
    ids=["process-on-another-app", "unknown-process", "empty-process"],
)
def test_a_process_the_app_does_not_run_is_404(service, process):
    from scalo.api import ProblemError

    from dfe_engine.api.v1.apps import _telemetry_name
    from dfe_engine.appmgmt import instances
    from dfe_engine.settings import DFESettings

    app = instances.instance_of(service, "default")

    with pytest.raises(ProblemError) as refused:
        _telemetry_name(app=app, process=process, settings=DFESettings(env="dev"))
    assert refused.value.status == 404
    assert refused.value.problem.code == "unknown_process"
