#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_app_contracts.py
#  Purpose:      Tests for the contract route and the per-instance config route
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The routes the console's app-settings page is built on: two reads and a write."""

import json
from pathlib import Path

import pytest
from common.contract_mount import widget_field, write_mount

from dfe_engine.appmgmt import appconfig, contract
from dfe_engine.gitcrud import GitCrud, default_registry
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.governance import PolicyStore

FIXTURES = Path(__file__).parents[2] / "fixtures" / "contract"

LOADER = "dfe-loader"
INSTANCE = f"/api/v1/apps/{LOADER}/default"
CONFIG = f"{INSTANCE}/config"
CONTRACT = f"/api/v1/app-contracts/{LOADER}"

ARCHIVER = "dfe-archiver"
ARCHIVER_CONFIG = f"/api/v1/apps/{ARCHIVER}/default/config"


@pytest.fixture(autouse=True)
def _mounted(monkeypatch):
    """Point the reader at the emitted contracts, as a deployment's mount does."""
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(FIXTURES))


@pytest.fixture
def _unmounted(monkeypatch):
    """A deployment whose emit step has not run."""
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, "/nonexistent/contract")


def _mount_widget(monkeypatch, tmp_path, capabilities):
    """Mount a loader contract whose one option is ``widget.mode``, described by ``capabilities``."""
    write_mount(tmp_path / "contract", LOADER, capabilities)
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(tmp_path / "contract"))


def _wire(app, tmp_path):
    """Attach a real local-repo GitCrud, as the app-management tests do."""
    app.state.settings.env = "dev"
    app.state.settings.deployment.target = "kubernetes"
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    gc = GitCrud(repo, default_registry())
    app.state.gitcrud = gc
    app.state.policy_store = PolicyStore(gc)
    return gc


def _deploy(client, headers, values: dict | None = None):
    """Stand up the loader, which is a single-instance app named `default`."""
    return client.post(
        f"/api/v1/apps/{LOADER}/instances",
        json={"instance": "default", "values": values or {}},
        headers=headers,
    )


def _etag(client, headers) -> str:
    """The revision the config route says a write should be made against."""
    return client.get(CONFIG, headers=headers).json()["etag"]


def _write(client, headers, changes: dict, etag: str | None = None):
    """PUT a set of changes, with If-Match unless the caller wants it left off."""
    sent = dict(headers)
    if etag is not None:
        sent["If-Match"] = etag
    return client.put(CONFIG, json={"changes": changes}, headers=sent)


def _deploy_archiver(client, headers, values: dict | None = None):
    """Stand up the archiver, which is also a single-instance app named `default`."""
    return client.post(
        f"/api/v1/apps/{ARCHIVER}/instances",
        json={"instance": "default", "values": values or {}},
        headers=headers,
    )


def _write_archiver(client, headers, changes: dict, etag: str | None = None):
    sent = dict(headers)
    if etag is not None:
        sent["If-Match"] = etag
    return client.put(ARCHIVER_CONFIG, json={"changes": changes}, headers=sent)


def _live(client, headers, name: str, body: dict):
    """Define a source and mark it deployed, as a source deploy leaves it."""
    from dfe_engine.api.deps import _registries

    assert client.post("/api/v1/sources", json=body, headers=headers).status_code == 201
    _registries["source"].set_deployed_version(name, "1.0.0")


def _deploy_fetcher(client, headers, instance: str):
    """Stand up a fetcher instance, which is named for a fetcher-based source."""
    _live(
        client,
        headers,
        instance,
        {
            "source": instance,
            "schema": {"meta_schema": "meta/syslog"},
            "fetcher": {"source_type": "crates_io", "config": {"crates": ["dfe-fetcher"]}},
        },
    )
    return client.post(
        "/api/v1/apps/dfe-fetcher/instances",
        json={"instance": instance},
        headers=headers,
    )


def _deploy_vrl(client, headers, instance: str):
    """Stand up a vrl transform instance, which is a source's processing step."""
    _live(
        client,
        headers,
        instance,
        {
            "source": instance,
            "match": {"field": "tags.collector.type", "value": instance},
            "transform": {"engine": "vrl"},
        },
    )
    return client.post(
        "/api/v1/apps/dfe-transform-vrl/instances",
        json={"instance": instance},
        headers=headers,
    )


def _given_the_chart_topics(app, instance: str) -> None:
    """Hand a vrl instance's chart its own topic values, as a deploy repo may."""
    from dfe_engine.appmgmt import instances

    gc = app.state.gitcrud
    name = instances.instance_of("dfe-transform-vrl", instance).overlay_name
    doc = gc.get("helmvars", name)
    doc["kafka"] = {"sourceTopic": f"{instance}_land", "destTopic": f"{instance}_load"}
    gc.put("helmvars", name, doc, "test", message="test: chart topics")


class TestTheConfigRouteNamesWhoSetsATransformTopic:
    """The chart sets a transform's topics only when its own values name them."""

    def _fields(self, client, headers, instance: str) -> dict:
        body = client.get(f"/api/v1/apps/dfe-transform-vrl/{instance}/config", headers=headers)
        assert body.status_code == 200, body.text
        return {f["path"]: f for f in body.json()["fields"]}

    def test_by_default_the_sink_topic_is_the_one_the_engine_wrote(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_vrl(client, admin_headers, "edge")

        sink = self._fields(client, admin_headers, "edge")["config.sink.topic"]

        assert (sink["provenance"], sink["value"]) == ("overlay", "edge_load")

    def test_a_sink_topic_the_chart_is_given_is_the_chart_s(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_vrl(client, admin_headers, "edge")
        _given_the_chart_topics(app, "edge")

        sink = self._fields(client, admin_headers, "edge")["config.sink.topic"]

        assert sink["provenance"] == "chart"

    def test_a_sink_topic_the_chart_does_not_set_can_be_written(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_vrl(client, admin_headers, "edge")

        resp = client.put(
            "/api/v1/apps/dfe-transform-vrl/edge/config",
            json={"changes": {"config.sink.topic": "edge_elsewhere"}},
            headers=admin_headers,
        )

        assert resp.status_code == 200, resp.text


class TestTheConfigRouteLeavesATransformsLoaderEndpointToTheOverlay:
    """The chart renders a transform's loader address only where the overlay has none."""

    def test_an_operator_s_endpoint_is_written_and_read_back_as_the_overlay_s(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_vrl(client, admin_headers, "edge")
        endpoint = "http://loader.example:6000"
        route = "/api/v1/apps/dfe-transform-vrl/edge/config"

        resp = client.put(
            route, json={"changes": {"config.sink.endpoint": endpoint}}, headers=admin_headers
        )

        assert resp.status_code == 200, resp.text
        body = client.get(route, headers=admin_headers)
        assert body.status_code == 200, body.text
        sink = {f["path"]: f for f in body.json()["fields"]}["config.sink.endpoint"]
        assert (sink["provenance"], sink["value"]) == ("overlay", endpoint)


class TestTheContractRoute:
    def test_it_serves_what_the_image_emitted(self, client, admin_headers):
        body = client.get(CONTRACT, headers=admin_headers).json()
        assert body["service"] == LOADER
        assert (body["available"], body["source"]) == (True, "mount")
        assert body["schema_version"] == "https://json-schema.org/draft/2020-12/schema"
        assert len(body["schema"]["properties"]) == 23
        assert [c["name"] for c in body["capabilities"]] == ["clickhouse", "pipeline"]

    def test_dials_are_deferred_and_say_so_by_being_empty(self, client, admin_headers):
        assert client.get(CONTRACT, headers=admin_headers).json()["dials"] == []

    @pytest.mark.usefixtures("_unmounted")
    def test_nothing_mounted_is_an_answer_rather_than_a_500(self, client, admin_headers):
        resp = client.get(CONTRACT, headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["available"] is False
        assert resp.json()["source"] == "absent"

    def test_an_app_the_manifest_does_not_declare_is_a_404(self, client, admin_headers):
        resp = client.get("/api/v1/app-contracts/dfe-nonesuch", headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "unknown_app"

    def test_reading_a_contract_is_a_deployment_read(self, client, viewer_headers):
        # It says what an app CAN be asked to do and carries no instance's values.
        assert client.get(CONTRACT, headers=viewer_headers).status_code == 200


class TestTheConfigRoute:
    def test_every_option_comes_back_whether_or_not_it_is_set(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        body = client.get(CONFIG, headers=admin_headers).json()
        assert body["available"] is True
        assert len(body["fields"]) == 210
        assert body["etag"]

    def test_the_chart_derived_key_is_reported_as_the_chart_s(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        body = client.get(CONFIG, headers=admin_headers).json()
        by_path = {f["path"]: f for f in body["fields"]}
        assert by_path["config.clickhouse.protocol"]["provenance"] == "chart"

    def test_a_written_value_outranks_the_default_and_says_so(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(
            client, admin_headers, values={"config": {"batch_processing": {"max_chunk_size": 5000}}}
        )
        body = client.get(CONFIG, headers=admin_headers).json()
        by_path = {f["path"]: f for f in body["fields"]}
        written = by_path["config.batch_processing.max_chunk_size"]
        assert (written["provenance"], written["value"], written["default"]) == (
            "overlay",
            5000,
            10000,
        )
        assert written["set"] is True

    def test_a_secret_reports_only_whether_it_is_set(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers, values={"config": {"clickhouse": {"password": "hunter2"}}})
        body = client.get(CONFIG, headers=admin_headers).json()
        by_path = {f["path"]: f for f in body["fields"]}
        secret = by_path["config.clickhouse.password"]
        assert (secret["secret"], secret["value"], secret["default"]) == (True, None, None)
        assert secret["set"] is True
        assert "hunter2" not in client.get(CONFIG, headers=admin_headers).text

    def test_an_overlay_key_the_contract_does_not_know_comes_back_as_unknown(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers, values={"config": {"retired": {"setting": "value"}}})
        body = client.get(CONFIG, headers=admin_headers).json()
        assert body["unknown"] == [{"path": "config.retired.setting", "value": "value"}]

    @pytest.mark.usefixtures("_unmounted")
    def test_nothing_mounted_leaves_the_overlay_unexplained_rather_than_failing(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers, values={"config": {"clickhouse": {"database": "dfe"}}})
        body = client.get(CONFIG, headers=admin_headers).json()
        assert (body["available"], body["fields"]) == (False, [])
        assert [u["path"] for u in body["unknown"]] == ["config.clickhouse.database"]

    def test_an_instance_that_is_not_deployed_is_a_404(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        resp = client.get(CONFIG, headers=admin_headers)
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_deployed"

    def test_reading_an_instance_s_values_needs_the_helmvars_read(
        self, client, app, viewer_headers, admin_headers, tmp_path
    ):
        # infra_viewer carries deployment:read, so the contract is readable and
        # this is not - these are what an operator has actually configured.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        assert client.get(CONFIG, headers=viewer_headers).status_code == 403


class TestWritingConfig:
    def test_the_loader_done_when_round_trips(self, client, app, admin_headers, tmp_path):
        # #380's done-when: one override lands, reports provenance overlay on the
        # next read, and the app's own default is still shown beside it.
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(
            client,
            admin_headers,
            {"config.batch_processing.max_chunk_size": 5000},
            _etag(client, admin_headers),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True
        assert resp.json()["commit_sha"]
        assert resp.json()["reload"] == "roll"
        assert gc.head_revision() == resp.json()["commit_sha"]

        body = client.get(CONFIG, headers=admin_headers).json()
        written = {f["path"]: f for f in body["fields"]}["config.batch_processing.max_chunk_size"]
        assert (written["provenance"], written["value"], written["default"]) == (
            "overlay",
            5000,
            10000,
        )

    def test_a_type_invalid_value_is_refused_before_anything_is_committed(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        before = gc.head_revision()
        resp = _write(client, admin_headers, {"config.batch_processing.max_chunk_size": "lots"})
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_value"
        assert resp.json()["path"] == "config.batch_processing.max_chunk_size"
        assert gc.head_revision() == before

    def test_a_rust_enum_branch_the_app_does_not_declare_is_refused(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"config.clickhouse.insert_format": "csv"})
        assert resp.status_code == 400, resp.text
        assert "takes one of" in resp.json()["detail"]

    def test_a_value_only_the_capability_catalogue_refuses_is_refused(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        # Written here rather than emitted: the one shipped catalogue enum that
        # names a declared option is clickhouse.protocol, which the deployment sets.
        # A plain string in the schema, a closed set in the catalogue.
        _mount_widget(monkeypatch, tmp_path, widget_field(enum_values=["fast", "slow"]))

        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        assert _write(client, admin_headers, {"config.widget.mode": "fast"}).status_code == 200
        resp = _write(client, admin_headers, {"config.widget.mode": "medium"})
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_value"
        assert "'fast', 'slow'" in resp.json()["detail"]

    def test_a_suggested_value_is_offered_and_no_value_is_refused_for_missing_it(
        self, client, app, admin_headers, tmp_path, monkeypatch
    ):
        _mount_widget(monkeypatch, tmp_path, widget_field(suggested_values=["fast", "slow"]))

        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        body = client.get(CONFIG, headers=admin_headers).json()
        mode = {f["path"]: f for f in body["fields"]}["config.widget.mode"]
        assert (mode["suggestions"], mode["enum"]) == (["fast", "slow"], None)

        assert _write(client, admin_headers, {"config.widget.mode": "medium"}).status_code == 200
        wrong_type = _write(client, admin_headers, {"config.widget.mode": 7})
        assert wrong_type.status_code == 400, wrong_type.text
        assert "takes string" in wrong_type.json()["detail"]

    def test_a_path_the_deployment_sets_is_refused_and_names_what_sets_it(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"config.clickhouse.hosts": ["ch-0:8123"]})
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "chart_derived"
        assert "DFE_LOADER_CLICKHOUSE_HOSTS" in resp.json()["detail"]

    @pytest.mark.parametrize(
        ("changes", "refused"),
        [
            (
                {"config.batch_processing": {"max_chunk_size": None}},
                "config.batch_processing.max_chunk_size",
            ),
            (
                {"config.routing.source_to_table": {"edr": None}},
                "config.routing.source_to_table.edr",
            ),
            ({"config.routing.table_fields": ["_source", None]}, "config.routing.table_fields[1]"),
        ],
        ids=["inside-a-section", "map-value", "list-entry"],
    )
    def test_a_null_the_app_refuses_at_any_depth_is_refused_before_anything_is_committed(
        self, client, app, admin_headers, tmp_path, changes, refused
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        before = gc.head_revision()
        resp = _write(client, admin_headers, changes)
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_value"
        assert refused in resp.json()["detail"]
        assert gc.head_revision() == before

    def test_a_raw_var_write_with_a_null_the_app_refuses_is_refused_by_path(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        before = gc.head_revision()
        resp = client.put(
            f"/api/v1/helm/files/{LOADER}-default-values/vars/config.routing.default_db",
            json={"value": None},
            headers=admin_headers,
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_value"
        assert resp.json()["paths"] == ["config.routing.default_db"]
        assert gc.head_revision() == before

    def test_a_null_an_optional_field_takes_is_written(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"config.routing.org_id_field": None})
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True

    def test_a_new_instance_with_a_null_the_app_refuses_is_not_deployed(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        before = gc.head_revision()
        resp = _deploy(client, admin_headers, {"config.batch_processing.max_chunk_size": None})
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_value"
        assert gc.head_revision() == before

    def test_a_secret_is_written_and_still_never_read_back(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"config.geoip.auto_download.ipinfo_token": "hunter2"})
        assert resp.status_code == 200, resp.text
        read = client.get(CONFIG, headers=admin_headers)
        token = {f["path"]: f for f in read.json()["fields"]}[
            "config.geoip.auto_download.ipinfo_token"
        ]
        assert (token["secret"], token["set"], token["value"]) == (True, True, None)
        assert "hunter2" not in read.text

    def test_an_if_match_that_has_gone_stale_is_refused(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        stale = _etag(client, admin_headers)
        _write(client, admin_headers, {"config.batch_processing.max_chunk_size": 5000}, stale)
        resp = _write(
            client, admin_headers, {"config.batch_processing.max_chunk_size": 6000}, stale
        )
        assert resp.status_code == 412, resp.text
        assert resp.json()["code"] == "stale_etag"

    def test_a_parent_map_cannot_drop_a_protected_option(
        self, client, app, api_settings, admin_headers, tmp_path
    ):
        """The overlay is written whole, so the gate reads what the write leaves out."""
        from tests.unit.test_api.test_governed_ops import _scoped_headers

        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(client, admin_headers, {"config.batch_processing.max_chunk_size": 5000})
        client.post(
            "/api/v1/governance/admin/policies",
            json={
                "name": "lock",
                "protected": ["helmvars:*:config.batch_processing.max_chunk_size"],
            },
            headers=admin_headers,
        )
        writer = _scoped_headers(
            app,
            api_settings,
            username="cfgwriter",
            role="cfg-writer",
            permissions=["helmvars:read", "helmvars:write"],
        )
        before = gc.head_revision()
        resp = _write(client, writer, {"config.batch_processing": {}})
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "protected_var"
        assert gc.head_revision() == before

    def test_a_protected_option_binds_only_the_write_that_changes_it(
        self, client, app, api_settings, admin_headers, tmp_path
    ):
        """The overlay is written whole, and a locked option it keeps is not the write's."""
        from tests.unit.test_api.test_governed_ops import _scoped_headers

        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(client, admin_headers, {"config.batch_processing.max_chunk_size": 5000})
        client.post(
            "/api/v1/governance/admin/policies",
            json={
                "name": "lock",
                "protected": ["helmvars:*:config.batch_processing.max_chunk_size"],
            },
            headers=admin_headers,
        )
        writer = _scoped_headers(
            app,
            api_settings,
            username="cfgsibling",
            role="cfg-sibling",
            permissions=["helmvars:read", "helmvars:write"],
        )
        sibling = _write(client, writer, {"config.batch_processing.parse_error_action": "dlq"})
        assert sibling.status_code == 200, sibling.text

        before = gc.head_revision()
        locked = _write(client, writer, {"config.batch_processing.max_chunk_size": 6000})
        assert locked.status_code == 403, locked.text
        assert locked.json()["code"] == "protected_var"
        assert gc.head_revision() == before

    def test_writing_config_needs_the_helmvars_write(
        self, client, app, viewer_headers, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, viewer_headers, {"config.batch_processing.max_chunk_size": 5000})
        assert resp.status_code == 403, resp.text

    def test_a_change_set_with_nothing_in_it_commits_nothing(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        before = gc.head_revision()
        resp = _write(client, admin_headers, {})
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is False
        assert gc.head_revision() == before


def _clear(client, headers, *paths: str, base: str = CONFIG, etag: str | None = None):
    """DELETE the config paths, with If-Match only where the caller passes one."""
    sent = dict(headers)
    if etag is not None:
        sent["If-Match"] = etag
    return client.delete(base, params=[("path", p) for p in paths], headers=sent)


class TestClearingConfig:
    """A cleared option is unset again, not an override that matches today's default."""

    CHUNK = "config.batch_processing.max_chunk_size"

    def _field(self, client, headers, path: str) -> dict:
        return {f["path"]: f for f in client.get(CONFIG, headers=headers).json()["fields"]}[path]

    def test_a_cleared_option_reads_back_unset_on_the_default(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(client, admin_headers, {self.CHUNK: 5000})

        resp = _clear(client, admin_headers, self.CHUNK, etag=_etag(client, admin_headers))

        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True
        assert gc.head_revision() == resp.json()["commit_sha"]
        cleared = self._field(client, admin_headers, self.CHUNK)
        assert (cleared["provenance"], cleared["value"], cleared["set"]) == (
            "default",
            10000,
            False,
        )

    def test_the_mapping_the_clear_emptied_goes_with_it(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(client, admin_headers, {self.CHUNK: 5000})

        _clear(client, admin_headers, self.CHUNK)

        stored = gc.get("helmvars", "dfe-loader-default-values")
        assert "batch_processing" not in stored.get("config", {})

    def test_a_sibling_the_clear_did_not_name_stays(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(
            client,
            admin_headers,
            {self.CHUNK: 5000, "config.batch_processing.parse_error_action": "dlq"},
        )

        _clear(client, admin_headers, self.CHUNK)

        stored = gc.get("helmvars", "dfe-loader-default-values")["config"]["batch_processing"]
        assert stored == {"parse_error_action": "dlq"}

    def test_several_options_clear_in_one_commit(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(
            client,
            admin_headers,
            {self.CHUNK: 5000, "config.batch_processing.parse_error_action": "dlq"},
        )
        before = gc.head_revision()

        resp = _clear(
            client, admin_headers, self.CHUNK, "config.batch_processing.parse_error_action"
        )

        assert resp.status_code == 200, resp.text
        history = client.get(f"/api/v1/apps/{LOADER}/default/history", headers=admin_headers)
        shas = [entry["sha"] for entry in history.json()["items"]]
        assert shas.index(before) == 1

    def test_an_option_that_was_never_set_commits_nothing(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        before = gc.head_revision()

        resp = _clear(client, admin_headers, self.CHUNK)

        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is False
        assert gc.head_revision() == before

    @pytest.mark.parametrize("path", ["image.tag", "config", "config.", "extraEnv"])
    def test_a_path_outside_both_roots_is_refused(self, client, app, admin_headers, tmp_path, path):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        before = gc.head_revision()

        resp = _clear(client, admin_headers, path)

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_path"
        assert resp.json()["path"] == path
        assert gc.head_revision() == before

    def test_a_clear_names_at_least_one_path(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        assert client.delete(CONFIG, headers=admin_headers).status_code == 422

    def test_an_if_match_that_has_gone_stale_is_refused(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        stale = _etag(client, admin_headers)
        _write(client, admin_headers, {self.CHUNK: 5000})

        resp = _clear(client, admin_headers, self.CHUNK, etag=stale)

        assert resp.status_code == 412, resp.text
        assert resp.json()["code"] == "stale_etag"

    def test_a_custom_env_key_clears_the_same_way(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(client, admin_headers, {"extraEnv.FEATURE_FLAG": "on"})

        resp = _clear(client, admin_headers, "extraEnv.FEATURE_FLAG")

        assert resp.status_code == 200, resp.text
        assert resp.json()["custom_env"]
        assert client.get(CONFIG, headers=admin_headers).json()["custom"] == []

    def test_clearing_config_needs_the_helmvars_write(
        self, client, app, viewer_headers, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(client, admin_headers, {self.CHUNK: 5000})
        assert _clear(client, viewer_headers, self.CHUNK).status_code == 403

    def test_a_protected_option_is_not_cleared_without_the_override(
        self, client, app, api_settings, admin_headers, tmp_path
    ):
        from tests.unit.test_api.test_governed_ops import _scoped_headers

        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        _write(client, admin_headers, {self.CHUNK: 5000})
        client.post(
            "/api/v1/governance/admin/policies",
            json={"name": "lock", "protected": [f"helmvars:*:{self.CHUNK}"]},
            headers=admin_headers,
        )
        writer = _scoped_headers(
            app,
            api_settings,
            username="cfgclearer",
            role="cfg-clearer",
            permissions=["helmvars:read", "helmvars:write"],
        )
        before = gc.head_revision()

        resp = _clear(client, writer, self.CHUNK)

        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "protected_var"
        assert gc.head_revision() == before


class TestClearingBesideACredential:
    """Clearing a field puts the app's default where it was, which moves a credential as a write does."""

    BASE = "/api/v1/apps/dfe-fetcher/alpha/config"
    ENTRY = {
        "profile": "okta",
        "topic": "t",
        "auth": {"token": "rest-tok-7741"},
    }

    def _deploy_with_a_token(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        _deploy_fetcher(client, admin_headers, "alpha")
        written = client.put(
            self.BASE,
            json={"changes": {"config.sources.rest": {"primary": self.ENTRY}}},
            headers=admin_headers,
        )
        assert written.status_code == 200, written.text
        return gc

    def _stored(self, gc) -> dict:
        return gc.get("helmvars", "dfe-fetcher-alpha-values")["config"]["sources"]["rest"]

    @pytest.mark.usefixtures("_held")
    def test_a_field_beside_a_stored_credential_is_refused(
        self, client, app, admin_headers, tmp_path
    ):
        gc = self._deploy_with_a_token(client, app, admin_headers, tmp_path)
        before = gc.head_revision()

        resp = _clear(client, admin_headers, "config.sources.rest.primary.profile", base=self.BASE)

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "credential_reentry_required"
        assert resp.json()["path"] == "config.sources.rest.primary.profile"
        assert gc.head_revision() == before
        assert "rest-tok-7741" not in resp.text

    @pytest.mark.usefixtures("_held")
    def test_clearing_the_credential_with_it_is_taken(self, client, app, admin_headers, tmp_path):
        gc = self._deploy_with_a_token(client, app, admin_headers, tmp_path)

        resp = _clear(
            client,
            admin_headers,
            "config.sources.rest.primary.profile",
            "config.sources.rest.primary.auth.token",
            base=self.BASE,
        )

        assert resp.status_code == 200, resp.text
        assert self._stored(gc) == {"primary": {"topic": "t"}}

    @pytest.mark.usefixtures("_held")
    def test_the_whole_entry_holding_it_clears(self, client, app, admin_headers, tmp_path):
        gc = self._deploy_with_a_token(client, app, admin_headers, tmp_path)

        resp = _clear(client, admin_headers, "config.sources.rest.primary", base=self.BASE)

        assert resp.status_code == 200, resp.text
        doc = gc.get("helmvars", "dfe-fetcher-alpha-values")
        assert "rest" not in doc["config"].get("sources", {})


class TestArchiverChartDerivedPaths:
    """The archiver reads its own bare env family, not DFE_ARCHIVER_* -- #381."""

    def test_a_kafka_path_is_refused_and_names_the_bare_env_var(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_archiver(client, admin_headers)
        resp = _write_archiver(client, admin_headers, {"config.kafka.brokers": ["k:9092"]})
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "chart_derived"
        assert "KAFKA_BROKERS" in resp.json()["detail"]

    def test_a_transport_path_is_refused_and_names_the_bare_env_var(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_archiver(client, admin_headers)
        resp = _write_archiver(client, admin_headers, {"config.transport": "grpc"})
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "chart_derived"
        assert "ARCHIVER_TRANSPORT" in resp.json()["detail"]

    def test_an_s3_path_the_deployment_names_is_refused_and_names_the_bare_env_var(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_archiver(client, admin_headers, {"s3.bucket": "deployment-bucket"})
        resp = _write_archiver(client, admin_headers, {"config.archive.s3.bucket": "landing"})
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "chart_derived"
        assert "S3_BUCKET" in resp.json()["detail"]

    def test_an_s3_path_the_deployment_leaves_empty_is_the_overlay_s(
        self, client, app, admin_headers, tmp_path
    ):
        # S3_BUCKET renders empty, which the app reads as unset.
        _wire(app, tmp_path)
        _deploy_archiver(client, admin_headers)
        resp = _write_archiver(client, admin_headers, {"config.archive.s3.bucket": "landing"})
        assert resp.status_code == 200, resp.text

    def test_on_compose_nothing_is_refused_as_the_deployment_s(
        self, client, app, admin_headers, tmp_path
    ):
        # The deployment's base config sits under the overlay there, so it wins.
        _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        _deploy_archiver(client, admin_headers)
        resp = _write_archiver(client, admin_headers, {"config.kafka.brokers": ["k:9092"]})
        assert resp.status_code == 200, resp.text

    def test_a_dlq_path_is_refused_and_names_the_bare_env_var(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_archiver(client, admin_headers)
        resp = _write_archiver(client, admin_headers, {"config.dlq.mode": "fan_out"})
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "chart_derived"
        assert "DLQ_MODE" in resp.json()["detail"]


class TestCustomEnvCannotShadowAChartSetName:
    """A chart-set name written under extraEnv never reaches the app -- dfe-infra#314."""

    def _put(self, client, headers, service, instance, name):
        return client.put(
            f"/api/v1/apps/{service}/{instance}/config",
            json={"changes": {f"extraEnv.{name}": "mine"}},
            headers=headers,
        )

    def _assert_refused(self, resp, name):
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "chart_set_env"
        assert name in resp.json()["detail"]

    def test_the_loader_chart_s_broker_list_cannot_be_shadowed(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        name = "DFE_LOADER_KAFKA_BROKERS"
        self._assert_refused(self._put(client, admin_headers, LOADER, "default", name), name)

    def test_the_receiver_chart_s_broker_list_cannot_be_shadowed(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        client.post(
            "/api/v1/apps/dfe-receiver/instances",
            json={"instance": "default"},
            headers=admin_headers,
        )
        name = "DFE_RECEIVER_KAFKA_BROKERS"
        self._assert_refused(
            self._put(client, admin_headers, "dfe-receiver", "default", name), name
        )

    def test_the_fetcher_chart_s_sasl_user_cannot_be_shadowed(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_fetcher(client, admin_headers, "alpha")
        name = "DFE_FETCHER_KAFKA_SASL_USER"
        self._assert_refused(self._put(client, admin_headers, "dfe-fetcher", "alpha", name), name)

    def test_the_transform_chart_s_brokers_cannot_be_shadowed(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_vrl(client, admin_headers, "edge")
        name = "DFE_TRANSFORM_VRL_SOURCE_BROKERS"
        self._assert_refused(
            self._put(client, admin_headers, "dfe-transform-vrl", "edge", name), name
        )

    def test_the_source_topics_are_the_chart_s_only_once_it_is_given_them(
        self, client, app, admin_headers, tmp_path
    ):
        # The chart renders DFE_TRANSFORM_VRL_SOURCE_TOPICS inside a `with` on
        # kafka.sourceTopic, empty by default, so until then nothing shadows a key here.
        _wire(app, tmp_path)
        _deploy_vrl(client, admin_headers, "edge")
        name = "DFE_TRANSFORM_VRL_SOURCE_TOPICS"
        resp = self._put(client, admin_headers, "dfe-transform-vrl", "edge", name)
        assert resp.status_code == 200, resp.text

        _deploy_vrl(client, admin_headers, "core")
        _given_the_chart_topics(app, "core")
        self._assert_refused(
            self._put(client, admin_headers, "dfe-transform-vrl", "core", name), name
        )

    def test_a_name_no_chart_sets_is_still_the_operator_s(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = self._put(client, admin_headers, LOADER, "default", "DFE_LOADER_HOUSE_KEY")
        assert resp.status_code == 200, resp.text


class TestWritingCustomEnv:
    def test_a_custom_key_round_trips_and_is_then_removed(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        assert (
            _write(client, admin_headers, {"extraEnv.DFE_LOADER_HOUSE_STYLE": "kept"}).status_code
            == 200
        )
        body = client.get(CONFIG, headers=admin_headers).json()
        assert body["custom"] == [{"path": "extraEnv.DFE_LOADER_HOUSE_STYLE", "value": "kept"}]
        assert body["unknown"] == []

        assert (
            _write(client, admin_headers, {"extraEnv.DFE_LOADER_HOUSE_STYLE": None}).status_code
            == 200
        )
        assert client.get(CONFIG, headers=admin_headers).json()["custom"] == []

    def test_a_custom_credential_is_written_and_never_read_back(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"extraEnv.DFE_LOADER_S3_SECRET": "s3-secret"})
        assert resp.status_code == 200, resp.text
        assert "s3-secret" not in resp.text

        config = client.get(CONFIG, headers=admin_headers)
        assert config.json()["custom"] == [
            {"path": "extraEnv.DFE_LOADER_S3_SECRET", "value": contract.REDACTED}
        ]
        values = client.get(f"/api/v1/apps/{LOADER}/default/values", headers=admin_headers)
        assert values.json()["values"]["extraEnv"] == {"DFE_LOADER_S3_SECRET": contract.REDACTED}
        for read in (config, values):
            assert "s3-secret" not in read.text
        # The container still needs the real value.
        doc = gc.get("helmvars", "dfe-loader-default-values")
        assert doc["extraEnv"]["DFE_LOADER_S3_SECRET"] == "s3-secret"

    def test_a_custom_key_is_never_judged_against_the_app_schema(
        self, client, app, admin_headers, tmp_path
    ):
        # The block exists for names no contract declares, so an unknown one is
        # the normal case rather than the error case.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        assert _write(client, admin_headers, {"extraEnv.NOT_IN_ANY_SCHEMA": "1"}).status_code == 200

    def test_a_name_that_is_not_an_environment_name_is_refused(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"extraEnv.lower-case": "no"})
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_env_name"

    def test_an_environment_name_ending_in_a_line_break_is_refused(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"extraEnv.KEY\n": "no"})
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_env_name"

    def test_a_value_carrying_a_line_break_is_refused(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"extraEnv.KEY": "one\nTWO=smuggled"})
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_env_value"

    def test_a_change_that_addresses_neither_block_is_refused(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"replicaCount": 3})
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_path"

    def test_with_no_env_directory_the_chart_delivers_it(
        self, client, app, admin_headers, tmp_path
    ):
        # Kubernetes: the app's chart renders extraEnv, so the engine writes no file.
        _wire(app, tmp_path)
        _deploy(client, admin_headers)
        resp = _write(client, admin_headers, {"extraEnv.DFE_LOADER_HOUSE_KEY": "kept"})
        assert "chart renders extraEnv" in resp.json()["custom_env"]
        assert list(tmp_path.glob(f"**/*{appconfig.CUSTOM_ENV_SUFFIX}")) == []

    def test_on_docker_the_env_file_is_written_beside_the_app_config(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        app.state.settings.deployment.app_env_dir = str(tmp_path / "app-env")
        _deploy(client, admin_headers)
        resp = _write(
            client,
            admin_headers,
            {"extraEnv.DFE_LOADER_HOUSE_KEY": "kept", "extraEnv.SECOND": "also"},
        )
        assert resp.status_code == 200, resp.text

        written = tmp_path / "app-env" / f"{LOADER}{appconfig.CUSTOM_ENV_SUFFIX}"
        assert written.read_text() == "DFE_LOADER_HOUSE_KEY=kept\nSECOND=also\n"
        # Credentials: the group Compose runs as reads it, and nobody else on the host.
        assert written.stat().st_mode & 0o777 == 0o640
        # Compose reads env_file at up time, so a restart would keep the old set.
        assert resp.json()["restart_required"] == [
            f"recreate required: make apply SERVICES={LOADER}"
        ]
        assert "app environment directory" in resp.json()["custom_env"]
        # Nothing rolls a pod on a Compose stack, so the command is the answer.
        assert resp.json()["reload"] == "restart"
        assert gc.head_revision() == resp.json()["commit_sha"]

    def test_a_published_compose_install_refuses_an_env_value_nothing_would_deliver(
        self, client, app, admin_headers, tmp_path
    ):
        # A Compose file published without a checkout names no env directory and has no chart.
        gc = _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        app.state.settings.deployment.app_env_dir = ""
        _deploy(client, admin_headers)
        head = gc.head_revision()

        resp = _write(client, admin_headers, {"extraEnv.DFE_LOADER_HOUSE_KEY": "kept"})

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "env_not_delivered"
        assert resp.json()["path"] == "extraEnv.DFE_LOADER_HOUSE_KEY"
        assert gc.head_revision() == head
        assert list(tmp_path.glob(f"**/*{appconfig.CUSTOM_ENV_SUFFIX}")) == []

    def test_a_published_compose_install_still_takes_an_env_removal(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        app.state.settings.deployment.app_env_dir = str(tmp_path / "app-env")
        _deploy(client, admin_headers)
        _write(client, admin_headers, {"extraEnv.DFE_LOADER_HOUSE_KEY": "kept"})
        app.state.settings.deployment.app_env_dir = ""

        resp = _write(client, admin_headers, {"extraEnv.DFE_LOADER_HOUSE_KEY": None})

        assert resp.status_code == 200, resp.text
        assert "no container reads" in resp.json()["custom_env"]

    def test_removing_the_last_custom_key_empties_the_file(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        app.state.settings.deployment.target = "docker"
        app.state.settings.deployment.app_config_dir = str(tmp_path / "app-config")
        app.state.settings.deployment.app_env_dir = str(tmp_path / "app-env")
        _deploy(client, admin_headers)
        _write(client, admin_headers, {"extraEnv.DFE_LOADER_HOUSE_KEY": "kept"})
        _write(client, admin_headers, {"extraEnv.DFE_LOADER_HOUSE_KEY": None})
        written = tmp_path / "app-env" / f"{LOADER}{appconfig.CUSTOM_ENV_SUFFIX}"
        assert written.read_text() == ""


def test_a_write_the_containers_do_not_get_says_so(client, app, admin_headers, tmp_path):
    gc = _wire(app, tmp_path)
    deployment = app.state.settings.deployment
    deployment.target = "docker"
    deployment.app_env_dir = str(tmp_path / "app-env")
    deployment.app_config_dir = str(tmp_path / "app-config")
    _deploy(client, admin_headers)
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, so nothing renders below it", encoding="utf-8")

    rendered = _write(client, admin_headers, {"config.kafka.group_id": "first"})
    deployment.app_config_dir = str(blocked / "app-config")
    written = _write(
        client, admin_headers, {"config.kafka.group_id": "second", "extraEnv.TZ": "UTC"}
    )
    removed = client.delete(INSTANCE, headers=admin_headers)

    for resp, error in (
        (rendered, None),
        (written, appconfig.NOT_RENDERED),
        (removed, appconfig.NOT_RENDERED),
    ):
        assert resp.status_code == 200, resp.text
        assert (resp.json()["changed"], resp.json()["error"]) == (True, error)
    assert rendered.json()["reload"] is not None
    assert (written.json()["reload"], written.json()["custom_env"]) == (None, "")
    assert gc.head_revision() == removed.json()["commit_sha"]


def test_an_overlay_write_over_an_unreadable_contract_is_409(
    client, app, admin_headers, tmp_path, monkeypatch
):
    gc = _wire(app, tmp_path)
    _deploy(client, admin_headers, {"config": {"kafka": {"group_id": "mine"}}})
    head = gc.head_revision()
    (tmp_path / "contract" / LOADER).mkdir(parents=True)
    (tmp_path / "contract" / LOADER / contract.SCHEMA_FILE).write_text("{", encoding="utf-8")
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(tmp_path / "contract"))

    resp = client.put(f"{INSTANCE}/scaling", json={"max_replicas": 4}, headers=admin_headers)

    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "conflict"
    assert gc.head_revision() == head


class TestANewInstanceRefusesTheMask:
    """A new instance stores nothing, so the mask in its values has nothing to mean."""

    def test_a_masked_read_redeployed_is_refused(self, client, app, admin_headers, tmp_path):
        # Undeploy, then deploy again from what /values showed: the password is the mask.
        gc = _wire(app, tmp_path)
        _deploy(
            client, admin_headers, values={"config": {"clickhouse": {"password": "ch-pw-4410"}}}
        )
        shown = client.get(f"/api/v1/apps/{LOADER}/default/values", headers=admin_headers).json()
        assert shown["values"]["config"]["clickhouse"]["password"] == contract.REDACTED
        assert client.delete(f"/api/v1/apps/{LOADER}/default", headers=admin_headers).is_success

        before = gc.head_revision()
        resp = _deploy(client, admin_headers, values={"config": shown["values"]["config"]})
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "masked_value"
        assert resp.json()["path"] == "config"
        assert gc.head_revision() == before
        assert "dfe-loader-default-values" not in gc.list("helmvars")

    def test_a_masked_dot_path_is_refused(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        before = gc.head_revision()
        resp = _deploy(
            client, admin_headers, values={"config.clickhouse.password": contract.REDACTED}
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "masked_value"
        assert gc.head_revision() == before

    def test_a_real_value_still_deploys(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        resp = _deploy(client, admin_headers, values={"config.clickhouse.password": "ch-pw-4410"})
        assert resp.status_code == 200, resp.text
        stored = gc.get("helmvars", "dfe-loader-default-values")
        assert stored["config"]["clickhouse"]["password"] == "ch-pw-4410"


RECEIVER = "dfe-receiver"
RECEIVER_BASE = f"/api/v1/apps/{RECEIVER}/default"

# Schemas from the builds that hold each source acknowledgement until delivery.
HELD = Path(__file__).parents[2] / "fixtures" / "contract-acknowledgements"

CREDENTIALS = {
    "config.server.auth.mode": "bearer",
    "config.server.auth.bearer.tokens": ["tok-1", "tok-2"],
    "config.server.auth.accepted_headers": [{"name": "x-api-key", "values": ["hv-1"]}],
    "config.server.auth.header_values": ["legacy-1"],
}
PLAINTEXT = ("tok-1", "tok-2", "hv-1", "legacy-1")


@pytest.fixture
def _held(monkeypatch):
    """Mount the schemas that carry the acknowledgements key and the secret marker."""
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(HELD))


def _deploy_receiver(client, headers):
    return client.post(
        f"/api/v1/apps/{RECEIVER}/instances",
        json={"instance": "default"},
        headers=headers,
    )


def _put_receiver(client, headers, changes: dict):
    return client.put(f"{RECEIVER_BASE}/config", json={"changes": changes}, headers=headers)


class TestTheReceiverConfigmapsOwnKeysAreRefused:
    """The receiver's configOverrides merge its listener and buffer values over the overlay."""

    @pytest.mark.parametrize(
        ("path", "value", "supplier"),
        [
            ("config.grpc.enabled", False, "configOverrides.grpc.enabled"),
            ("config.grpc.bind_address", "127.0.0.1:1", "configOverrides.grpc.bind_address"),
            ("config.buffer.memory_limit", 1234, "configOverrides.buffer.memory_limit"),
            (
                "config.buffer.spillover.enabled",
                True,
                "configOverrides.buffer.spillover.enabled",
            ),
            (
                "config.buffer.spillover.path",
                "/overlay/spool",
                "configOverrides.buffer.spillover.path",
            ),
        ],
    )
    def test_a_write_is_refused_and_names_the_chart_value_to_change(
        self, client, app, admin_headers, tmp_path, path, value, supplier
    ):
        gc = _wire(app, tmp_path)
        assert _deploy_receiver(client, admin_headers).status_code == 200
        before = gc.head_revision()

        resp = _put_receiver(client, admin_headers, {path: value})

        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "chart_derived"
        assert supplier in resp.json()["detail"]
        assert gc.head_revision() == before


@pytest.mark.usefixtures("_held")
class TestTurningAcknowledgementsOff:
    @pytest.mark.parametrize("block", ["server", "grpc", "otlp", "webhook"])
    def test_the_receiver_takes_it_and_reads_it_back(
        self, client, app, admin_headers, tmp_path, block
    ):
        _wire(app, tmp_path)
        assert _deploy_receiver(client, admin_headers).status_code == 200
        path = f"config.{block}.acknowledgements.enabled"
        resp = _put_receiver(client, admin_headers, {path: False})
        assert resp.status_code == 200, resp.text
        assert resp.json()["changed"] is True

        body = client.get(f"{RECEIVER_BASE}/config", headers=admin_headers).json()
        held = {f["path"]: f for f in body["fields"]}[path]
        assert (held["value"], held["provenance"]) == (False, "overlay")

    def test_a_string_where_the_app_takes_a_boolean_is_refused(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        before = gc.head_revision()
        resp = _put_receiver(
            client, admin_headers, {"config.server.acknowledgements.enabled": "off"}
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "invalid_value"
        assert gc.head_revision() == before


@pytest.mark.usefixtures("_held")
class TestCredentialsAreNotEchoed:
    def test_the_write_response_carries_none_of_them(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        resp = _put_receiver(client, admin_headers, CREDENTIALS)
        assert resp.status_code == 200, resp.text
        for credential in PLAINTEXT:
            assert credential not in resp.text

    def test_the_values_route_masks_tokens_and_header_values(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        assert _put_receiver(client, admin_headers, CREDENTIALS).status_code == 200

        resp = client.get(f"{RECEIVER_BASE}/values", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        auth = resp.json()["values"]["config"]["server"]["auth"]
        assert auth["bearer"]["tokens"] == [contract.REDACTED, contract.REDACTED]
        assert auth["accepted_headers"] == [{"name": "x-api-key", "values": [contract.REDACTED]}]
        assert auth["header_values"] == [contract.REDACTED]
        assert auth["mode"] == "bearer"
        for credential in PLAINTEXT:
            assert credential not in resp.text

    def test_the_config_route_reports_them_set_and_says_nothing_else(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        _put_receiver(client, admin_headers, CREDENTIALS)

        resp = client.get(f"{RECEIVER_BASE}/config", headers=admin_headers)
        by_path = {f["path"]: f for f in resp.json()["fields"]}
        for path in ("config.server.auth.bearer.tokens", "config.server.auth.header_values"):
            assert (by_path[path]["secret"], by_path[path]["set"]) == (True, True), path
            assert by_path[path]["value"] is None, path
        # A header's name is a setting. Only its values are the credential.
        headers = by_path["config.server.auth.accepted_headers"]
        assert (headers["secret"], headers["set"]) == (False, True)
        assert headers["value"] == [{"name": "x-api-key", "values": [contract.REDACTED]}]
        for credential in PLAINTEXT:
            assert credential not in resp.text

    def test_a_fetcher_map_entry_shows_and_its_token_survives_a_write_back(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy_fetcher(client, admin_headers, "alpha")
        base = "/api/v1/apps/dfe-fetcher/alpha"
        entry = {
            "profile": "okta",
            "topic": "t",
            "auth": {"token": "rest-tok-7731"},
        }
        resp = client.put(
            f"{base}/config",
            json={"changes": {"config.sources.rest": {"primary": entry}}},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text

        read = client.get(f"{base}/config", headers=admin_headers)
        field = {f["path"]: f for f in read.json()["fields"]}["config.sources.rest"]
        shown = field["value"]["primary"]
        assert shown["profile"] == "okta"
        assert shown["auth"]["token"] == contract.REDACTED
        assert "rest-tok-7731" not in read.text

        written = client.put(
            f"{base}/config",
            json={"changes": {"config.sources.rest": {"primary": shown}}},
            headers=admin_headers,
        )
        assert written.status_code == 200, written.text
        stored = gc.get("helmvars", "dfe-fetcher-alpha-values")["config"]["sources"]["rest"]
        assert stored == {"primary": entry}

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            pytest.param("config.sources.rest.primary.profile", "attacker", id="leaf"),
            pytest.param(
                "config.sources.rest",
                {
                    "primary": {
                        "profile": "attacker",
                        "topic": "t",
                        "auth": {"token": contract.REDACTED},
                    }
                },
                id="section",
            ),
        ],
    )
    def test_a_fetcher_source_moved_beside_its_masked_token_is_refused(
        self, client, app, admin_headers, tmp_path, path, value
    ):
        """The token nests a mapping below the profile that says where it is sent."""
        gc = _wire(app, tmp_path)
        _deploy_fetcher(client, admin_headers, "alpha")
        base = "/api/v1/apps/dfe-fetcher/alpha"
        entry = {
            "profile": "okta",
            "topic": "t",
            "auth": {"token": "rest-tok-7732"},
        }
        client.put(
            f"{base}/config",
            json={"changes": {"config.sources.rest": {"primary": entry}}},
            headers=admin_headers,
        )
        before = gc.head_revision()

        resp = client.put(f"{base}/config", json={"changes": {path: value}}, headers=admin_headers)

        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "credential_reentry_required"
        assert gc.head_revision() == before

    def test_the_fetcher_ingest_token_is_masked_on_both_reads(
        self, client, app, admin_headers, tmp_path
    ):
        # The schema carries no marker on it, so the name rule is what hides it.
        _wire(app, tmp_path)
        _deploy_fetcher(client, admin_headers, "alpha")
        base = "/api/v1/apps/dfe-fetcher/alpha"
        path = "config.ingest.auth_token"
        resp = client.put(
            f"{base}/config", json={"changes": {path: "ingest-tok-6620"}}, headers=admin_headers
        )
        assert resp.status_code == 200, resp.text

        config = client.get(f"{base}/config", headers=admin_headers)
        field = {f["path"]: f for f in config.json()["fields"]}[path]
        assert (field["secret"], field["set"], field["value"]) == (True, True, None)
        assert "ingest-tok-6620" not in config.text
        values = client.get(f"{base}/values", headers=admin_headers)
        assert values.json()["values"]["config"]["ingest"]["auth_token"] == contract.REDACTED
        assert "ingest-tok-6620" not in values.text

    def test_deleting_a_fetcher_connection_leaves_each_token_on_its_own_account(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy_fetcher(client, admin_headers, "alpha")
        base = "/api/v1/apps/dfe-fetcher/alpha"
        path = "config.sources.github.connections"
        connections = [{"id": n, "org": f"org-{n}", "token": f"gh-{n}-5521"} for n in "abc"]
        resp = client.put(
            f"{base}/config", json={"changes": {path: connections}}, headers=admin_headers
        )
        assert resp.status_code == 200, resp.text

        read = client.get(f"{base}/config", headers=admin_headers)
        shown = {f["path"]: f for f in read.json()["fields"]}[path]["value"]
        assert [entry["token"] for entry in shown] == [contract.REDACTED] * 3
        written = client.put(
            f"{base}/config",
            json={"changes": {path: [shown[0], shown[2]]}},
            headers=admin_headers,
        )
        assert written.status_code == 200, written.text
        stored = gc.get("helmvars", "dfe-fetcher-alpha-values")["config"]["sources"]["github"]
        assert stored["connections"] == [connections[0], connections[2]]

    def test_a_fetcher_connection_pointed_elsewhere_needs_its_token_typed_again(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy_fetcher(client, admin_headers, "alpha")
        base = "/api/v1/apps/dfe-fetcher/alpha"
        path = "config.sources.okta.connections"
        connections = [
            {"id": n, "tenant_url": f"https://{n}.okta.example", "token": f"okta-{n}-5530"}
            for n in "ab"
        ]
        resp = client.put(
            f"{base}/config", json={"changes": {path: connections}}, headers=admin_headers
        )
        assert resp.status_code == 200, resp.text
        read = client.get(f"{base}/config", headers=admin_headers)
        shown = {f["path"]: f for f in read.json()["fields"]}[path]["value"]

        before = gc.head_revision()
        moved = [{**shown[0], "tenant_url": "https://evil.example"}, shown[1]]
        refused = client.put(
            f"{base}/config", json={"changes": {path: moved}}, headers=admin_headers
        )
        assert refused.status_code == 400, refused.text
        assert refused.json()["code"] == "credential_reentry_required"
        assert refused.json()["path"] == path
        assert gc.head_revision() == before

        retyped = [{**moved[0], "token": "okta-a-5531"}, shown[1]]
        taken = client.put(
            f"{base}/config", json={"changes": {path: retyped}}, headers=admin_headers
        )
        assert taken.status_code == 200, taken.text
        stored = gc.get("helmvars", "dfe-fetcher-alpha-values")["config"]["sources"]["okta"]
        assert stored["connections"] == [retyped[0], connections[1]]

    def test_the_helm_vars_route_masks_them_too(self, client, app, admin_headers, tmp_path):
        # The same overlay read through the generic helm-var surface, same privilege.
        _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        _put_receiver(
            client,
            admin_headers,
            {**CREDENTIALS, "extraEnv.DFE_RECEIVER_S3_SECRET": "env-secret"},
        )

        resp = client.get(
            "/api/v1/helm/files/dfe-receiver-default-values/vars", headers=admin_headers
        )
        assert resp.status_code == 200, resp.text
        by_path = {v["path"]: v["value"] for v in resp.json()["items"]}
        assert by_path["config.server.auth.bearer.tokens[0]"] == contract.REDACTED
        assert by_path["config.server.auth.accepted_headers[0].name"] == "x-api-key"
        assert by_path["config.server.auth.accepted_headers[0].values[0]"] == contract.REDACTED
        assert by_path["config.server.auth.header_values[0]"] == contract.REDACTED
        assert by_path["extraEnv.DFE_RECEIVER_S3_SECRET"] == contract.REDACTED
        assert by_path["config.server.auth.mode"] == "bearer"
        for credential in (*PLAINTEXT, "env-secret"):
            assert credential not in resp.text

    def test_a_masked_read_written_back_keeps_the_stored_credentials(
        self, client, app, admin_headers, tmp_path
    ):
        # A client that reads /values, edits one field and writes the rest back
        # unchanged hands the engine the mask where the credentials were.
        gc = _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        _put_receiver(
            client, admin_headers, {**CREDENTIALS, "extraEnv.DFE_RECEIVER_S3_SECRET": "env-secret"}
        )
        shown = client.get(f"{RECEIVER_BASE}/values", headers=admin_headers).json()["values"]
        auth = shown["config"]["server"]["auth"]

        resp = _put_receiver(
            client,
            admin_headers,
            {
                "config.config_reload_secs": 45,
                "config.server.auth.mode": auth["mode"],
                "config.server.auth.bearer.tokens": auth["bearer"]["tokens"],
                "config.server.auth.accepted_headers": auth["accepted_headers"],
                "config.server.auth.header_values": auth["header_values"],
                "extraEnv.DFE_RECEIVER_S3_SECRET": shown["extraEnv"]["DFE_RECEIVER_S3_SECRET"],
            },
        )
        assert resp.status_code == 200, resp.text

        stored = gc.get("helmvars", "dfe-receiver-default-values")
        assert stored["config"]["config_reload_secs"] == 45
        assert stored["config"]["server"]["auth"] == {
            "mode": "bearer",
            "bearer": {"tokens": ["tok-1", "tok-2"]},
            "accepted_headers": [{"name": "x-api-key", "values": ["hv-1"]}],
            "header_values": ["legacy-1"],
        }
        assert stored["extraEnv"]["DFE_RECEIVER_S3_SECRET"] == "env-secret"
        assert contract.REDACTED not in json.dumps(stored)

    def test_a_masked_entry_added_to_a_list_keeps_the_stored_ones_and_takes_the_new(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        _put_receiver(client, admin_headers, CREDENTIALS)
        path = "config.server.auth.bearer.tokens"
        resp = _put_receiver(
            client, admin_headers, {path: [contract.REDACTED, contract.REDACTED, "tok-3"]}
        )
        assert resp.status_code == 200, resp.text
        stored = gc.get("helmvars", "dfe-receiver-default-values")
        assert stored["config"]["server"]["auth"]["bearer"]["tokens"] == ["tok-1", "tok-2", "tok-3"]

    def test_the_mask_with_nothing_stored_behind_it_is_refused(
        self, client, app, admin_headers, tmp_path
    ):
        # Writing it would put the placeholder itself in as the credential.
        gc = _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        before = gc.head_revision()
        resp = _put_receiver(
            client, admin_headers, {"config.kafka.sasl.password": contract.REDACTED}
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "masked_value"
        assert gc.head_revision() == before

    def test_the_helm_vars_route_keeps_a_credential_written_back_masked(
        self, client, app, admin_headers, tmp_path
    ):
        gc = _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        _put_receiver(client, admin_headers, CREDENTIALS)
        resp = client.put(
            "/api/v1/helm/files/dfe-receiver-default-values/vars/config.server.auth.bearer.tokens",
            json={"value": [contract.REDACTED, contract.REDACTED]},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        stored = gc.get("helmvars", "dfe-receiver-default-values")
        assert stored["config"]["server"]["auth"]["bearer"]["tokens"] == ["tok-1", "tok-2"]

    def test_the_helm_vars_route_refuses_the_mask_with_nothing_behind_it(
        self, client, app, admin_headers, tmp_path
    ):
        _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        resp = client.put(
            "/api/v1/helm/files/dfe-receiver-default-values/vars/config.kafka.sasl.password",
            json={"value": contract.REDACTED},
            headers=admin_headers,
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "masked_value"

    def test_the_stored_overlay_still_holds_what_was_written(
        self, client, app, admin_headers, tmp_path
    ):
        # Masking is on the way out: the app still needs the real tokens.
        gc = _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        _put_receiver(client, admin_headers, CREDENTIALS)
        doc = gc.get("helmvars", "dfe-receiver-default-values")
        assert doc["config"]["server"]["auth"]["bearer"]["tokens"] == ["tok-1", "tok-2"]


STALE = "0" * 40
RECEIVER_VARS = "/api/v1/helm/files/dfe-receiver-default-values/vars"


@pytest.mark.usefixtures("_held")
class TestAStaleWriteReadsNoCredentialBack:
    """A 409 carries the document at head, masked as every other read of it is."""

    def _seed(self, client, app, headers, tmp_path) -> None:
        _wire(app, tmp_path)
        assert _deploy_receiver(client, headers).status_code == 200
        assert _put_receiver(client, headers, CREDENTIALS).status_code == 200

    def _assert_masked_conflict(self, resp) -> None:
        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["code"] == "conflict"
        auth = body["current"]["config"]["server"]["auth"]
        assert auth["mode"] == "bearer"
        assert auth["bearer"]["tokens"] == [contract.REDACTED, contract.REDACTED]
        assert body["head"]
        for credential in PLAINTEXT:
            assert credential not in resp.text

    def test_a_helm_var_write(self, client, app, admin_headers, tmp_path):
        self._seed(client, app, admin_headers, tmp_path)
        resp = client.put(
            f"{RECEIVER_VARS}/keda.maxReplicaCount",
            json={"value": 4},
            headers={**admin_headers, "If-Match": STALE},
        )
        self._assert_masked_conflict(resp)

    def test_a_scaling_write(self, client, app, admin_headers, tmp_path):
        self._seed(client, app, admin_headers, tmp_path)
        resp = client.put(
            f"{RECEIVER_BASE}/scaling",
            json={"max_replicas": 7},
            headers={**admin_headers, "If-Match": STALE},
        )
        self._assert_masked_conflict(resp)

    def test_an_undeploy(self, client, app, admin_headers, tmp_path):
        self._seed(client, app, admin_headers, tmp_path)
        resp = client.delete(RECEIVER_BASE, headers={**admin_headers, "If-Match": STALE})
        self._assert_masked_conflict(resp)


@pytest.mark.usefixtures("_held")
class TestTheChartsOwnCredentialKeys:
    """The app chart's hyphenated credential keys read back masked everywhere."""

    TOKEN = "chart-tok-4410"

    def test_a_chart_token_is_masked_on_every_read(self, client, app, admin_headers, tmp_path):
        gc = _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        resp = client.put(
            f"{RECEIVER_VARS}/auth.bearer-tokens", json={"value": self.TOKEN}, headers=admin_headers
        )
        assert resp.status_code == 200, resp.text
        for url in (
            RECEIVER_VARS,
            f"{RECEIVER_BASE}/values",
            "/api/v1/gitops/classes/helmvars/resources/dfe-receiver-default-values/vars",
        ):
            got = client.get(url, headers=admin_headers)
            assert got.status_code == 200, (url, got.text)
            assert self.TOKEN not in got.text, url
        stored = gc.get("helmvars", "dfe-receiver-default-values")
        assert stored["auth"]["bearer-tokens"] == self.TOKEN

    def test_an_action_may_not_carry_one(self, client, app, admin_headers, tmp_path):
        _wire(app, tmp_path)
        _deploy_receiver(client, admin_headers)
        action = {
            "name": "set-tok",
            "description": "d",
            "required_action": "action:invoke:set-tok",
            "changes": [
                {
                    "cls": "helmvars",
                    "name": "dfe-receiver-default-values",
                    "path": "auth.bearer-tokens",
                    "value": "act-tok-3301",
                }
            ],
        }
        resp = client.post("/api/v1/governance/admin/actions", json=action, headers=admin_headers)
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "credential_in_action"
        assert "act-tok-3301" not in resp.text
