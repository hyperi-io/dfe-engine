#  Project:      dfe-engine
#  File:         tests/unit/test_appmgmt/test_appconfig.py
#  Purpose:      Tests for rendering an app's native config where no chart does it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What a Compose container actually reads after the engine has written.

Every assertion here is on the RENDERED FILE, not on the overlay it came from:
the whole point of this layer is that the overlay stopped short of the container,
so proving the overlay changed would prove nothing.
"""

import dataclasses
import errno
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

import pytest
from scalo.logger import logger

from dfe_engine.appmgmt import appconfig, files, instances, routing
from dfe_engine.appmgmt.catalogue import descriptor, file_set
from dfe_engine.gitcrud.engine import set_path
from dfe_engine.settings import DFESettings
from dfe_engine.source.models import Source
from dfe_engine.yaml_utils import yaml_dump, yaml_load

from .conftest import FakeRegistry

ACTOR = "test"
RECEIVER = "dfe-receiver"
LOADER = "dfe-loader"
VRL = "dfe-transform-vrl"
VECTOR = "dfe-transform-vector"
ELASTIC = "dfe-transform-elastic"

MOUNT = "/etc/dfe/apps"


@pytest.fixture
def captured_logs():
    """Lines scalo's logger emits during the test, with the fields bound to each."""
    lines: list[str] = []
    sink_id = logger.add(lines.append, level="DEBUG", format="{level} {message} {extra}")
    yield lines
    logger.remove(sink_id)


def _settings(
    tmp_path,
    *,
    target: str = "docker",
    app_config_dir: str | None = None,
    app_env_dir: str | None = None,
):
    """A Compose deployment that renders its apps' config into tmp_path."""
    out = tmp_path / "app-config" if app_config_dir is None else app_config_dir
    env_out = tmp_path / "app-env" if app_env_dir is None else app_env_dir
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    return DFESettings(
        env="dev",
        transport={"default": "bus"},
        deployment={
            "profile": "docker-single",
            "target": target,
            "app_config_dir": str(out),
            "app_config_base_dir": str(base),
            "app_config_mount": MOUNT,
            "app_env_dir": str(env_out),
        },
    )


def _source(name: str) -> Source:
    """One receiver-matched active source, which is all the loader compile reads."""
    return Source.model_validate(
        {
            "source": name,
            "state": "active",
            "match": {"field": "_json.app", "operator": "equals", "value": name},
        }
    )


def _env_file(settings, service: str) -> Path:
    return Path(settings.deployment.app_env_dir) / f"{service}{appconfig.CUSTOM_ENV_SUFFIX}"


def _base(settings, service: str, body: str) -> None:
    base = Path(settings.deployment.app_config_base_dir)
    (base / f"{service}.yaml").write_text(body, encoding="utf-8")


def _put(crud, app, doc) -> None:
    crud.put(instances.HELMVARS_CLASS, app.overlay_name, doc, ACTOR, message="test: put")


def _deploy(crud, service: str, instance: str = "default", **values):
    app = instances.instance_of(service, instance)
    doc = instances.initial_overlay(app)
    for path, value in values.items():
        set_path(doc, path.replace("__", "."), value)
    _put(crud, app, doc)
    return app


def _app_dir(settings, service: str, instance: str = "") -> Path:
    """Where this app's container reads from: per instance for a per-config app."""
    root = Path(settings.deployment.app_config_dir) / service
    return root / instance if instance else root


def _rendered(settings, service: str, instance: str = ""):
    app = descriptor(service)
    return yaml_load(_app_dir(settings, service, instance) / app.config_file)


def _index(settings, service: str) -> Path:
    return Path(settings.deployment.app_env_dir) / f"{service}{appconfig.INSTANCE_INDEX_SUFFIX}"


class TestWhetherItRunsAtAll:
    def test_a_deployment_with_a_chart_renders_nothing_here(self, tmp_path):
        assert not appconfig.enabled(_settings(tmp_path, target="kubernetes"))

    def test_a_compose_stack_that_names_no_directory_renders_nothing(self, tmp_path):
        assert not appconfig.enabled(_settings(tmp_path, app_config_dir=""))

    def test_a_compose_stack_that_names_one_renders(self, tmp_path):
        assert appconfig.enabled(_settings(tmp_path))

    def test_only_the_apps_that_read_a_config_file_are_rendered(self, tmp_path):
        rendered = {a.service for a in appconfig.renderable(_settings(tmp_path))}
        assert RECEIVER in rendered
        # The console carries no data-plane config, so nothing is rendered for it.
        assert "dfe-ui" not in rendered
        assert "dfe-hyperdx" not in rendered

    def test_the_elastic_transform_is_rendered_on_docker_single(self, tmp_path):
        # It reads config.yaml and the profile seeds it idle, so the stack writes
        # the file the app exits without rather than leaving the directory absent.
        rendered = {a.service for a in appconfig.renderable(_settings(tmp_path))}

        assert "dfe-transform-elastic" in rendered


class TestARenderThatStopsPartWay:
    def test_it_reports_the_apps_already_written(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, RECEIVER)
        appconfig.render(crud, settings)
        _deploy(crud, RECEIVER, config__server__bind_address="0.0.0.0:9999")
        later = _app_dir(settings, "dfe-transform-elastic")
        shutil.rmtree(later)
        later.write_text("", encoding="utf-8")
        failures: list[str] = []

        hints = appconfig.render_and_report(crud, settings, failures)

        assert any(RECEIVER in hint for hint in hints)
        assert failures == [appconfig.NOT_RENDERED]


class TestWhatTheContainerReads:
    def test_the_deployment_base_survives_and_the_overlay_wins(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _base(settings, LOADER, "clickhouse:\n  hosts: [clickhouse:8123]\nkafka:\n  group: old\n")
        _deploy(crud, LOADER, config__kafka__group="new")

        appconfig.render(crud, settings)

        config = _rendered(settings, LOADER)
        assert config["clickhouse"]["hosts"] == ["clickhouse:8123"]
        assert config["kafka"]["group"] == "new"

    def test_a_list_the_overlay_names_replaces_the_base_rather_than_extending_it(
        self, crud, tmp_path
    ):
        # The engine owns a routing block WHOLE, so an appended base rule would
        # route records the sources no longer name.
        settings = _settings(tmp_path)
        _base(settings, RECEIVER, "rules:\n  rules:\n    - id: base\n")
        _deploy(crud, RECEIVER, config__rules__rules=[{"id": "app"}])

        appconfig.render(crud, settings)

        assert _rendered(settings, RECEIVER)["rules"]["rules"] == [{"id": "app"}]

    def test_a_setting_the_sources_do_not_derive_survives_a_source_deploy(self, crud, tmp_path):
        # The deployment turns the loader's dead letter off in its base config.
        # The compiled block owns the table map and must leave that switch alone.
        settings = _settings(tmp_path)
        _base(settings, LOADER, "routing:\n  dlq:\n    enabled: false\n")
        app = instances.instance_of(LOADER, "default")
        doc = instances.initial_overlay(app)
        routing.sync(app.descriptor, doc, FakeRegistry([_source("filebeat")]), settings)
        _put(crud, app, doc)

        appconfig.render(crud, settings)

        config = _rendered(settings, LOADER)
        assert config["routing"]["dlq"] == {"enabled": False}
        assert config["routing"]["source_to_table"] == {"filebeat": "filebeat"}

    @pytest.mark.parametrize(
        ("id_", "transform", "expected"),
        [
            (
                "agent_names_its_program",
                {"engine": "elastic", "variant": "filebeat.cisco_asa.default"},
                {"name": "filebeat.cisco_asa.default"},
            ),
            (
                "agentless_leaves_the_name_unwritten",
                {"engine": "elastic", "mode": "agentless"},
                {"mode": "agentless"},
            ),
            (
                "agentless_with_a_fallback_and_candidates",
                {
                    "engine": "elastic",
                    "mode": "agentless",
                    "detect": {
                        "unmatched": "fallback",
                        "fallback": "filebeat.cisco_asa.default",
                        "candidates": ["filebeat.cisco_asa.default", "filebeat.cisco_ftd.default"],
                    },
                },
                {
                    "mode": "agentless",
                    "detect": {
                        "unmatched": "fallback",
                        "fallback": "filebeat.cisco_asa.default",
                        "candidates": ["filebeat.cisco_asa.default", "filebeat.cisco_ftd.default"],
                    },
                },
            ),
            (
                "conf_is_written_whole_beside_the_name",
                {
                    "engine": "elastic",
                    "variant": "filebeat.cisco_nexus.default",
                    "conf": {
                        "tz_offset": "+10:00",
                        "tz_map": [{"tz_short": "AEST", "tz_long": "Australia/Sydney"}],
                    },
                },
                {
                    "name": "filebeat.cisco_nexus.default",
                    "conf": {
                        "tz_offset": "+10:00",
                        "tz_map": [{"tz_short": "AEST", "tz_long": "Australia/Sydney"}],
                    },
                },
            ),
            (
                "no_conf_writes_no_conf_key",
                {"engine": "elastic", "variant": "filebeat.cisco_nexus.default", "conf": {}},
                {"name": "filebeat.cisco_nexus.default"},
            ),
        ],
    )
    def test_the_elastic_transform_file_carries_the_sources_mode_and_detect(
        self, crud, tmp_path, id_, transform, expected
    ):
        settings = _settings(tmp_path)
        source = Source.model_validate(
            {
                "source": "syslog",
                "state": "active",
                "match": {"field": "_json.app", "operator": "equals", "value": "syslog"},
                "transform": transform,
            }
        )
        app = instances.instance_of(ELASTIC, "syslog")
        doc = instances.initial_overlay(app)
        routing.sync(app.descriptor, doc, FakeRegistry([source]), settings, instance="syslog")
        _put(crud, app, doc)

        appconfig.render(crud, settings)

        written = _rendered(settings, ELASTIC, "syslog")["source"]
        assert {
            k: v for k, v in written.items() if k in {"name", "mode", "detect", "conf"}
        } == expected, id_
        assert written["topics"] == ["syslog_land"]

    def test_an_app_with_no_overlay_still_gets_the_deployment_base(self, crud, tmp_path):
        # The resident container is started before any source exists, so it needs
        # a config file to idle on.
        settings = _settings(tmp_path)
        _base(settings, VRL, "source:\n  topics: []\n")

        appconfig.render(crud, settings)

        assert _rendered(settings, VRL)["source"]["topics"] == []

    def test_a_null_never_reaches_the_file_a_rust_app_reads(self, crud, tmp_path):
        # dfe-loader reads all three as plain Strings, which a strict YAML parser refuses a null for.
        settings = _settings(tmp_path)
        _base(settings, LOADER, "kafka:\n  group:\n  client_id: dfe-loader\n  topics: []\n")
        # An overlay null over a base value clears it, as it does over a chart default.
        _deploy(crud, LOADER, config__kafka__client_id=None, config__routing__default_db=None)

        appconfig.render(crud, settings)

        config = _rendered(settings, LOADER)
        assert _null_paths(config) == []
        assert config["kafka"] == {"topics": []}
        assert "default_db" not in config.get("routing", {})

    def test_a_row_compiled_with_no_value_names_no_value(self, crud, tmp_path):
        # scalo-rs MatchConfig.value is Option<String> with a serde default.
        from dfe_engine.orgs.tenancy import Tenancy

        settings = _settings(tmp_path)
        source = Source.model_validate(
            {
                "source": "edr",
                "state": "active",
                "match": {"field": "edr.vendor", "operator": "exists"},
            }
        )
        app = instances.instance_of(RECEIVER, "default")
        doc = instances.initial_overlay(app)
        routing.sync(app.descriptor, doc, FakeRegistry([source]), settings, tenancy=Tenancy())
        _put(crud, app, doc)

        appconfig.render(crud, settings)

        config = _rendered(settings, RECEIVER)
        assert config["rules"]["rules"] == [
            {
                "id": "source.edr",
                "match": {"field": "edr.vendor", "op": "exists"},
                "set": {"_source": {"value": "edr"}},
            }
        ]
        assert _null_paths(config) == []

    def test_nulls_are_left_out_at_any_depth_and_list_entries_stay_in_place(self):
        config = {
            "a": None,
            "b": {"c": None, "d": [{"e": None, "f": 1}, None, "g"]},
            "h": {"i": None},
        }

        assert appconfig.without_nulls(config) == {"b": {"d": [{"f": 1}, None, "g"]}, "h": {}}
        # The render's own merged dict is left as it was.
        assert config["a"] is None


def _null_paths(node, path: str = "") -> list[str]:
    """Every mapping key in a parsed config whose value is null, as a dot path."""
    if isinstance(node, dict):
        found = []
        for key, value in node.items():
            sub = f"{path}.{key}" if path else str(key)
            found.extend([sub] if value is None else _null_paths(value, sub))
        return found
    if isinstance(node, list):
        found = []
        for i, value in enumerate(node):
            found.extend(_null_paths(value, f"{path}[{i}]"))
        return found
    return []


class TestFileSets:
    """A per-config app's file sets sit under its own instance directory."""

    def test_a_program_reaches_the_directory_the_config_names(self, crud, tmp_path):
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "filebeat")
        doc = instances.read_overlay(crud, app)
        files.upsert_file(doc, file_set(VRL, "transforms"), "100_filebeat.vrl", ".marked = true\n")
        _put(crud, app, doc)

        appconfig.render(crud, settings)

        config = _rendered(settings, VRL, "filebeat")
        assert config["transforms"]["dir"] == f"{MOUNT}/{VRL}/filebeat/transforms"
        written = _app_dir(settings, VRL, "filebeat") / "transforms" / "100_filebeat.vrl"
        assert written.read_text(encoding="utf-8") == ".marked = true\n"

    def test_a_removed_program_leaves_the_directory(self, crud, tmp_path):
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "filebeat")
        doc = instances.read_overlay(crud, app)
        files.upsert_file(doc, file_set(VRL, "transforms"), "gone.vrl", ".a = 1\n")
        _put(crud, app, doc)
        appconfig.render(crud, settings)

        files.delete_file(doc, file_set(VRL, "transforms"), "gone.vrl")
        _put(crud, app, doc)
        appconfig.render(crud, settings)

        directory = _app_dir(settings, VRL, "filebeat") / "transforms"
        assert list(directory.iterdir()) == []

    def test_a_source_with_no_program_yet_gets_the_directories_its_config_names(
        self, crud, tmp_path
    ):
        # dfe-transform-vector exits at startup when transforms.dir is not a directory.
        settings = _settings(tmp_path)
        _deploy(crud, VECTOR, "accprune")

        appconfig.render(crud, settings)

        config = _rendered(settings, VECTOR, "accprune")
        assert config["transforms"]["dir"] == f"{MOUNT}/{VECTOR}/accprune/transforms"
        assert (_app_dir(settings, VECTOR, "accprune") / "transforms").is_dir()
        # An empty entries set names no table, so no entry points into the directory.
        assert "enrichment_tables" not in config
        assert (_app_dir(settings, VECTOR, "accprune") / "enrichment").is_dir()

    def test_an_empty_set_whose_directory_is_missing_gets_it_back_without_a_restart(
        self, crud, tmp_path
    ):
        # The state an engine that never created the directory left behind.
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "filebeat")
        appconfig.render(crud, settings)
        directory = _app_dir(settings, VRL, "filebeat") / "transforms"
        shutil.rmtree(directory)

        rendered = {r.container: r for r in appconfig.render(crud, settings)}

        assert directory.is_dir()
        assert not rendered[f"{VRL}-filebeat"].changed
        assert rendered[f"{VRL}-filebeat"].restart_hint == ""

    def test_an_app_with_no_source_keeps_the_directories_its_base_config_names(
        self, crud, tmp_path
    ):
        # The resident container reads the app-level render, beside the instance directories.
        settings = _settings(tmp_path)

        appconfig.render(crud, settings)

        assert _rendered(settings, VRL)["transforms"]["dir"] == f"{MOUNT}/{VRL}/transforms"
        assert (_app_dir(settings, VRL) / "transforms").is_dir()

    def test_a_new_program_rewrites_the_config_the_app_watches(self, crud, tmp_path):
        # The app polls its config file, and a program appearing in a directory
        # that file already names moves nothing it can see.
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "filebeat")
        appconfig.render(crud, settings)
        target = _app_dir(settings, VRL, "filebeat") / "config.yaml"
        before = target.stat().st_mtime_ns

        doc = instances.read_overlay(crud, app)
        files.upsert_file(doc, file_set(VRL, "transforms"), "100_filebeat.vrl", ".a = 1\n")
        _put(crud, app, doc)
        appconfig.render(crud, settings)

        assert target.stat().st_mtime_ns != before

    def test_a_table_the_app_names_entry_by_entry_gets_a_derived_entry(self, crud, tmp_path):
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "filebeat")
        doc = instances.read_overlay(crud, app)
        files.upsert_file(doc, file_set(VRL, "enrichment"), "timezones.csv", "a,b\n1,2\n")
        _put(crud, app, doc)

        appconfig.render(crud, settings)

        assert _rendered(settings, VRL, "filebeat")["enrichment_tables"] == [
            {"name": "timezones", "path": f"{MOUNT}/{VRL}/filebeat/enrichment/timezones.csv"}
        ]

    def test_an_entry_named_at_the_chart_s_mount_is_pointed_at_this_render(self, crud, tmp_path):
        # The overlay names each table where the chart mounts it, which is not
        # where Compose mounts this render. The author's key columns go with it.
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "filebeat")
        doc = instances.read_overlay(crud, app)
        tables = file_set(VRL, "enrichment")
        authored = {"name": "geo", "path": f"{tables.mount_path}/geo.csv", "key_columns": ["ip"]}
        set_path(doc, "config.enrichment_tables", [authored])
        files.upsert_file(doc, tables, "geo.csv", "ip,cc\n")
        files.upsert_file(doc, tables, "timezones.csv", "a,b\n1,2\n")
        _put(crud, app, doc)
        overlay = instances.read_overlay(crud, app)["config"]["enrichment_tables"]
        assert overlay[1] == {"name": "timezones", "path": f"{tables.mount_path}/timezones.csv"}

        appconfig.render(crud, settings)

        here = f"{MOUNT}/{VRL}/filebeat/enrichment"
        assert _rendered(settings, VRL, "filebeat")["enrichment_tables"] == [
            {"name": "geo", "path": f"{here}/geo.csv", "key_columns": ["ip"]},
            {"name": "timezones", "path": f"{here}/timezones.csv"},
        ]

    def test_an_entry_the_config_already_names_is_left_alone(self, crud, tmp_path):
        # That one carries the author's key columns. A derived entry would turn
        # every lookup into a full scan.
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "filebeat")
        doc = instances.read_overlay(crud, app)
        set_path(
            doc,
            "config.enrichment_tables",
            [{"name": "timezones", "path": "/elsewhere.csv", "key_columns": ["zone"]}],
        )
        files.upsert_file(doc, file_set(VRL, "enrichment"), "timezones.csv", "a,b\n1,2\n")
        _put(crud, app, doc)

        appconfig.render(crud, settings)

        entries = _rendered(settings, VRL, "filebeat")["enrichment_tables"]
        assert entries == [{"name": "timezones", "path": "/elsewhere.csv", "key_columns": ["zone"]}]

    @staticmethod
    def _warnings(monkeypatch) -> list[tuple[str, dict]]:
        seen: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            appconfig.logger, "warning", lambda message, **fields: seen.append((message, fields))
        )
        return seen

    def test_a_declared_entry_whose_file_was_removed_is_kept_and_named(
        self, crud, tmp_path, monkeypatch
    ):
        # Kept for its key columns. The render rewrote the directory, so its path is dead.
        seen = self._warnings(monkeypatch)
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "filebeat")
        doc = instances.read_overlay(crud, app)
        orphan = {
            "name": "geo",
            "path": f"{MOUNT}/{VRL}/filebeat/enrichment/geo.csv",
            "key_columns": ["ip"],
        }
        set_path(doc, "config.enrichment_tables", [orphan])
        files.upsert_file(doc, file_set(VRL, "enrichment"), "timezones.csv", "a,b\n1,2\n")
        _put(crud, app, doc)

        appconfig.render(crud, settings)

        entries = _rendered(settings, VRL, "filebeat")["enrichment_tables"]
        assert orphan in entries
        named = [fields for _, fields in seen if fields.get("entry") == "geo"]
        assert named == [
            {
                "file_set": "enrichment",
                "entry": "geo",
                "missing_file": "geo.csv",
                "path": orphan["path"],
            }
        ]

    def test_an_entry_pointing_outside_the_set_is_not_called_an_orphan(
        self, crud, tmp_path, monkeypatch
    ):
        # A file baked into the image or mounted by the chart never passes through the set.
        seen = self._warnings(monkeypatch)
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "filebeat")
        doc = instances.read_overlay(crud, app)
        set_path(doc, "config.enrichment_tables", [{"name": "geo", "path": "/opt/baked/geo.csv"}])
        _put(crud, app, doc)

        appconfig.render(crud, settings)

        assert [fields for _, fields in seen if fields.get("entry") == "geo"] == []


class TestOneContainerPerInstance:
    """A per-config app runs one container per source, so it renders one config each."""

    def test_two_instances_of_one_app_read_their_own_config(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "crowdstrike-eu", config__sink__topic="crowdstrike-eu_load")
        _deploy(crud, VRL, "crowdstrike-us", config__sink__topic="crowdstrike-us_load")

        appconfig.render(crud, settings)

        assert _rendered(settings, VRL, "crowdstrike-eu")["sink"]["topic"] == "crowdstrike-eu_load"
        assert _rendered(settings, VRL, "crowdstrike-us")["sink"]["topic"] == "crowdstrike-us_load"

    def test_each_instance_is_reported_against_its_own_container(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "crowdstrike-eu")
        _deploy(crud, VRL, "crowdstrike-us")

        rendered = [r for r in appconfig.render(crud, settings) if r.service == VRL]

        assert [r.container for r in rendered] == [
            f"{VRL}-crowdstrike-eu",
            f"{VRL}-crowdstrike-us",
        ]

    def test_the_deployer_is_told_which_containers_to_declare(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "crowdstrike-eu")
        _deploy(crud, VRL, "crowdstrike-us")

        appconfig.render(crud, settings)

        assert _index(settings, VRL).read_text() == "crowdstrike-eu\ncrowdstrike-us\n"

    def test_an_app_with_no_source_declares_no_container(self, crud, tmp_path):
        # A deployment that never adds a transformed source starts with none running,
        # rather than with one container holding an empty config.
        settings = _settings(tmp_path)

        appconfig.render(crud, settings)

        assert _index(settings, VRL).read_text() == ""

    def test_a_deleted_source_takes_its_container_and_its_config_with_it(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "crowdstrike-eu")
        gone = _deploy(crud, VRL, "crowdstrike-us")
        appconfig.render(crud, settings)

        crud.delete(instances.HELMVARS_CLASS, gone.overlay_name, ACTOR, message="test: rm")
        appconfig.render(crud, settings)

        assert _index(settings, VRL).read_text() == "crowdstrike-eu\n"
        assert not _app_dir(settings, VRL, "crowdstrike-us").exists()

    def test_an_index_the_engine_cannot_open_for_writing_is_still_replaced(
        self, crud, tmp_path, captured_logs
    ):
        # The operator's checkout can hold an index another user created, which the
        # engine reaches only through the directory. Owner read-only stands in for it.
        if os.geteuid() == 0:
            pytest.skip("root opens a read-only file for writing")
        settings = _settings(tmp_path)
        index = _index(settings, VRL)
        index.parent.mkdir(parents=True)
        index.write_text("", encoding="utf-8")
        index.chmod(0o444)
        _deploy(crud, VRL, "crowdstrike-eu")

        appconfig.render(crud, settings)

        assert index.read_text(encoding="utf-8") == "crowdstrike-eu\n"
        # The deployer reads it through the directory's group, as Compose does an env file.
        assert index.stat().st_mode & 0o777 == 0o640
        assert index.stat().st_gid == index.parent.stat().st_gid
        warning = [line for line in captured_logs if line.startswith("WARNING ")]
        assert not [line for line in warning if index.name in line]

    def test_an_unwritable_env_directory_does_not_cost_the_apps_their_config(self, crud, tmp_path):
        # That directory is the operator's own checkout, so its mode is theirs to
        # fix. The containers still have to get the config they read.
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "crowdstrike-eu")
        env_dir = Path(settings.deployment.app_env_dir)
        env_dir.mkdir(parents=True, exist_ok=True)
        env_dir.chmod(0o500)

        try:
            appconfig.render(crud, settings)
        finally:
            env_dir.chmod(0o700)

        assert _rendered(settings, VRL, "crowdstrike-eu") is not None

    def test_a_stack_wide_app_keeps_its_one_directory(self, crud, tmp_path):
        # The loader is one deployment for the whole stack, so its config stays
        # where its committed container already mounts it.
        settings = _settings(tmp_path)
        _deploy(crud, LOADER)

        appconfig.render(crud, settings)

        assert (_app_dir(settings, LOADER) / "loader.yaml").is_file()
        assert not _index(settings, LOADER).exists()


FETCHER = "dfe-fetcher"


def _fetch(crud, instance: str, **values):
    """One fetcher instance as the compiler writes it, its stanza keyed under its own name."""
    stanza = {f"config__sources__rest__{instance}__topic": instance, **values}
    return _deploy(crud, FETCHER, instance, **stanza)


class TestOneContainerForEverySource:
    """The fetcher declares shared_instance, so Compose runs one for all of its sources."""

    def test_two_instances_merge_into_the_one_file_and_no_index(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _fetch(crud, "github-releases")
        _fetch(crud, "wikipedia")

        rendered = [r for r in appconfig.render(crud, settings) if r.service == FETCHER]

        config = _rendered(settings, FETCHER)
        assert config["sources"]["rest"] == {
            "github-releases": {"topic": "github-releases"},
            "wikipedia": {"topic": "wikipedia"},
        }
        # Bound to the app rather than to either source, so the cursor keys stay put.
        assert config["instance_id"] == FETCHER
        assert [r.container for r in rendered] == [FETCHER]
        assert not _index(settings, FETCHER).exists()
        assert not _app_dir(settings, FETCHER, "wikipedia").exists()

    def test_a_source_added_to_a_running_fetcher_needs_no_restart(self, crud, tmp_path):
        # The fetcher's reload starts an added source, so the published install,
        # which has no make to run, is handed no command.
        settings = _settings(tmp_path)
        _fetch(crud, "github-releases")
        appconfig.render(crud, settings)
        _fetch(crud, "wikipedia")

        rendered = [r for r in appconfig.render(crud, settings) if r.service == FETCHER]

        assert [r.changed for r in rendered] == [True]
        assert appconfig.restart_hints(rendered) == []

    def test_a_fetcher_with_no_source_still_gets_the_deployment_base(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _base(settings, FETCHER, "scheduler:\n  default_interval_secs: 60\n")

        appconfig.render(crud, settings)

        assert _rendered(settings, FETCHER) == {"scheduler": {"default_interval_secs": 60}}
        assert not _index(settings, FETCHER).exists()

    @pytest.mark.parametrize(
        ("second", "reason"),
        [
            # A flat family is one stanza per process, so a second source of it clashes.
            (
                {"config__sources__okta__topic": "okta-b"},
                ": its config.sources.okta.topic is already set by another source",
            ),
            # One process stamps one org on everything it emits.
            ({"config__org_id": "acme"}, ": its config.org_id differs from okta-a's"),
        ],
    )
    def test_an_instance_the_one_process_cannot_take_is_named_and_not_run(
        self, crud, tmp_path, second, reason
    ):
        settings = _settings(tmp_path)
        _deploy(crud, FETCHER, "okta-a", config__sources__okta__topic="okta-a")
        _deploy(crud, FETCHER, "okta-b", **second)

        rendered = appconfig.render(crud, settings)

        assert _rendered(settings, FETCHER)["sources"]["okta"] == {"topic": "okta-a"}
        hints = [h for h in appconfig.restart_hints(rendered) if h.startswith("not run:")]
        assert hints == [
            f"not run: source 'okta-b' cannot share the one {FETCHER} this deployment runs{reason}"
        ]

    def test_a_newcomer_that_clashes_never_evicts_the_running_source(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, FETCHER, "okta-b", config__sources__okta__topic="okta-b")
        appconfig.render(crud, settings)
        # Sorts first, so name order alone would have put it in place of okta-b.
        newcomer = _deploy(crud, FETCHER, "okta-a", config__sources__okta__topic="okta-a")

        refusal = appconfig.shared_refusal(
            crud, descriptor(FETCHER), "okta-a", instances.read_overlay(crud, newcomer), settings
        )
        rendered = appconfig.render(crud, settings)

        reason = "its config.sources.okta.topic is already set by another source"
        assert refusal == (
            f"source 'okta-a' cannot share the one {FETCHER} this deployment runs: {reason}"
        )
        assert _rendered(settings, FETCHER)["sources"]["okta"] == {"topic": "okta-b"}
        assert [h for h in appconfig.restart_hints(rendered) if "okta-a" in h] == [
            f"not run: {refusal}"
        ]

    def test_a_render_after_per_instance_fetchers_retires_their_index_dirs_and_env(
        self, crud, tmp_path
    ):
        settings = _settings(tmp_path)
        env_dir = Path(settings.deployment.app_env_dir)
        env_dir.mkdir(parents=True)
        _index(settings, FETCHER).write_text("old-a\nold-b\n", encoding="utf-8")
        (env_dir / f"{FETCHER}-old-a{appconfig.CUSTOM_ENV_SUFFIX}").write_text(
            "KEY=1\n", encoding="utf-8"
        )
        for name in ("old-a", "old-b"):
            (_app_dir(settings, FETCHER, name)).mkdir(parents=True)
        _fetch(crud, "wikipedia")

        rendered = appconfig.render(crud, settings)

        assert not _index(settings, FETCHER).exists()
        assert not (env_dir / f"{FETCHER}-old-a{appconfig.CUSTOM_ENV_SUFFIX}").exists()
        assert not _app_dir(settings, FETCHER, "old-a").exists()
        assert not _app_dir(settings, FETCHER, "old-b").exists()
        assert _rendered(settings, FETCHER)["sources"]["rest"] == {
            "wikipedia": {"topic": "wikipedia"}
        }
        removed = [r.container for r in rendered if r.service == FETCHER and r.removed]
        assert removed == [f"{FETCHER}-old-a", f"{FETCHER}-old-b"]
        assert appconfig.REMOVE_HINT in appconfig.restart_hints(rendered)

    @pytest.mark.parametrize("service", [FETCHER, VRL], ids=["shared", "per-instance"])
    def test_a_render_that_may_not_prune_keeps_what_an_instance_it_lacks_left(
        self, crud, tmp_path, service
    ):
        settings = _settings(tmp_path)
        env_dir = Path(settings.deployment.app_env_dir)
        env_dir.mkdir(parents=True)
        _index(settings, service).write_text("unseen\n", encoding="utf-8")
        env = env_dir / f"{service}-unseen{appconfig.CUSTOM_ENV_SUFFIX}"
        env.write_text("KEY=1\n", encoding="utf-8")
        _app_dir(settings, service, "unseen").mkdir(parents=True)

        rendered = appconfig.render(crud, settings, prune=False)

        assert _index(settings, service).read_text(encoding="utf-8") == "unseen\n"
        assert env.exists()
        assert _app_dir(settings, service, "unseen").is_dir()
        assert not [r for r in rendered if r.removed]

    @pytest.mark.parametrize("here", [["wikipedia"], []], ids=["another", "none"])
    def test_a_render_that_may_not_prune_keeps_the_sources_this_clone_lacks(
        self, crud, tmp_path, here
    ):
        settings = _settings(tmp_path)
        unseen = _fetch(crud, "github-releases")
        appconfig.render(crud, settings)
        crud.delete(instances.HELMVARS_CLASS, unseen.overlay_name, ACTOR, message="test: rm")
        for name in here:
            _fetch(crud, name)

        appconfig.render(crud, settings, prune=False)

        assert _rendered(settings, FETCHER)["sources"]["rest"] == {
            name: {"topic": name} for name in ["github-releases", *here]
        }

    @pytest.mark.parametrize(
        ("held", "extra"),
        [
            pytest.param({"rest": {"wikipedia": {"topic": "old", "gone": 1}}}, {}, id="stanza"),
            pytest.param({"db": {"wikipedia": {"topic": "wikipedia"}}}, {}, id="moved-family"),
            pytest.param({"aws": {"topic": "old", "gone": 1}}, {}, id="flat-family-here"),
            pytest.param(
                {"okta": {"topic": "unseen"}},
                {"okta": {"topic": "unseen"}},
                id="flat-family-lacked",
            ),
        ],
    )
    def test_a_render_that_may_not_prune_writes_this_clone_s_sources_as_they_are(
        self, crud, tmp_path, held, extra
    ):
        settings = _settings(tmp_path)
        _fetch(crud, "wikipedia")
        _deploy(crud, FETCHER, "trail", config__sources__aws__topic="trail")
        appconfig.render(crud, settings)
        ours = _rendered(settings, FETCHER)
        path = _app_dir(settings, FETCHER) / descriptor(FETCHER).config_file
        yaml_dump({**ours, "sources": held}, path)

        appconfig.render(crud, settings, prune=False)

        assert _rendered(settings, FETCHER)["sources"] == {**ours["sources"], **extra}

    def test_a_render_that_may_not_prune_adds_a_new_instance_to_the_index(self, crud, tmp_path):
        settings = _settings(tmp_path)
        Path(settings.deployment.app_env_dir).mkdir(parents=True)
        _index(settings, VRL).write_text("unseen\n", encoding="utf-8")
        _deploy(crud, VRL, "edge")

        appconfig.render(crud, settings, prune=False)

        assert _index(settings, VRL).read_text(encoding="utf-8") == "edge\nunseen\n"

    def test_a_kubernetes_deployment_renders_nothing_for_it(self, crud, tmp_path):
        # The chart renders one deployment per overlay there, unchanged.
        settings = _settings(tmp_path, target="kubernetes")
        _fetch(crud, "github-releases")
        _fetch(crud, "wikipedia")

        assert appconfig.render(crud, settings) == []
        assert not appconfig.shares_one_container(descriptor(FETCHER), settings)
        assert not (tmp_path / "app-config").exists()

    @pytest.mark.parametrize(
        ("target", "service", "instance", "expected"),
        [
            # One shared container reports as the app, never as an instance name.
            ("docker", FETCHER, "adsb-tracks", FETCHER),
            ("kubernetes", FETCHER, "adsb-tracks", f"{FETCHER}-adsb-tracks"),
            # A transform runs a container per source in either target.
            ("docker", VRL, "edge", f"{VRL}-edge"),
            ("docker", LOADER, "default", LOADER),
        ],
        ids=["docker-shared-fetcher", "k8s-fetcher", "docker-transform", "docker-loader"],
    )
    def test_an_instance_reports_under_the_name_its_container_sets(
        self, tmp_path, target, service, instance, expected
    ):
        settings = _settings(tmp_path, target=target)

        app = instances.instance_of(service, instance)

        assert appconfig.reporting_name(app, settings) == expected

    def test_retiring_the_fetcher_s_instances_leaves_every_transform_s_alone(self, crud, tmp_path):
        # A transform runs one container per source, so its index, directories and
        # env files are its own and a fetcher's retirement must not reach them.
        settings = _settings(tmp_path)
        env_dir = Path(settings.deployment.app_env_dir)
        env_dir.mkdir(parents=True)
        _index(settings, FETCHER).write_text("old-a\n", encoding="utf-8")
        _app_dir(settings, FETCHER, "old-a").mkdir(parents=True)
        for name in ("cisco-ios", "filebeat"):
            app = _deploy(crud, VRL, name)
            doc = instances.read_overlay(crud, app)
            files.upsert_file(doc, file_set(VRL, "transforms"), f"100_{name}.vrl", ".x = 1\n")
            set_path(doc, "extraEnv.STAMP", name)
            _put(crud, app, doc)
        _fetch(crud, "wikipedia")

        appconfig.render(crud, settings)

        assert not _index(settings, FETCHER).exists()
        assert _index(settings, VRL).read_text(encoding="utf-8") == "cisco-ios\nfilebeat\n"
        for name in ("cisco-ios", "filebeat"):
            program = _app_dir(settings, VRL, name) / "transforms" / f"100_{name}.vrl"
            assert program.read_text(encoding="utf-8") == ".x = 1\n"
            assert _rendered(settings, VRL, name)["transforms"]["dir"] == (
                f"{MOUNT}/{VRL}/{name}/transforms"
            )
            assert _env_file(settings, f"{VRL}-{name}").read_text(encoding="utf-8") == (
                f"STAMP={name}\n"
            )


class TestEveryOverlayWriterMeetsTheSharedContainer:
    """The deploy repo's own write check, so no writer reaches a commit around it."""

    @pytest.fixture
    def judged(self, tmp_path):
        settings = _settings(tmp_path)
        appconfig.judge_writes_by(lambda: settings)
        yield settings
        appconfig.judge_writes_by(None)

    def _running(self, crud, settings) -> None:
        _deploy(crud, FETCHER, "crates-b", config__sources__crates_io__topic="crates-b")
        appconfig.render(crud, settings)

    def test_a_key_write_that_clashes_is_refused_before_it_commits(self, crud, judged):
        self._running(crud, judged)
        newcomer = instances.instance_of(FETCHER, "crates-a").overlay_name

        with pytest.raises(appconfig.SharedInstanceConflictError, match="cannot share"):
            crud.set_key(
                instances.HELMVARS_CLASS,
                newcomer,
                "config.sources.crates_io.topic",
                "crates-a",
                ACTOR,
            )

        assert newcomer not in crud.list(instances.HELMVARS_CLASS)

    def test_an_action_that_would_make_an_overlay_clash_is_refused(self, crud, judged):
        # An action may not create a source-bound instance, so it edits a running one.
        from dfe_engine.governance import ActionDef, ActionStore, VarChange
        from dfe_engine.governance.actions import InvalidDocumentError

        self._running(crud, judged)
        other = _deploy(crud, FETCHER, "pypi-a", config__sources__pypi__topic="pypi-a")
        appconfig.render(crud, judged)
        store = ActionStore(crud)
        store.save(
            ActionDef(
                name="stamp-acme",
                description="x",
                required_action="action:invoke:stamp-acme",
                changes=[
                    VarChange(
                        cls=instances.HELMVARS_CLASS,
                        name=other.overlay_name,
                        path="config.org_id",
                        value="acme",
                    )
                ],
            ),
            actor="admin",
        )

        with pytest.raises(InvalidDocumentError, match="cannot share"):
            store.invoke("stamp-acme", actor="bob")

        polled = _rendered(judged, FETCHER)["sources"]
        assert polled["crates_io"] == {"topic": "crates-b"}
        assert polled["pypi"] == {"topic": "pypi-a"}
        assert "org_id" not in instances.read_overlay(crud, other).get("config", {})

    def test_a_delete_of_a_running_source_still_goes_through(self, crud, judged):
        self._running(crud, judged)
        running = instances.instance_of(FETCHER, "crates-b").overlay_name

        crud.delete(instances.HELMVARS_CLASS, running, ACTOR, message="test: rm")

        assert running not in crud.list(instances.HELMVARS_CLASS)


class TestCustomEnvironment:
    def test_the_overlay_block_becomes_one_file_per_compose_service(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, LOADER, extraEnv__SECOND="also", extraEnv__DFE_LOADER_HOUSE_KEY="kept")

        appconfig.render(crud, settings)

        # Sorted, so an unordered overlay does not rewrite the file every render.
        assert _env_file(settings, LOADER).read_text() == (
            "DFE_LOADER_HOUSE_KEY=kept\nSECOND=also\n"
        )

    def test_the_flat_env_form_of_the_elastic_detect_keys_reaches_the_container(
        self, crud, tmp_path
    ):
        # The app reads these names itself and a list is one comma-joined string, so
        # extraEnv carries them as scalars like any other variable.
        settings = _settings(tmp_path)
        _deploy(
            crud,
            ELASTIC,
            "syslog",
            extraEnv__DFE_TRANSFORM_ELASTIC_SOURCE_MODE="agentless",
            extraEnv__DFE_TRANSFORM_ELASTIC_SOURCE_DETECT_UNMATCHED="fallback",
            extraEnv__DFE_TRANSFORM_ELASTIC_SOURCE_DETECT_FALLBACK="filebeat.cisco_ios.default",
            extraEnv__DFE_TRANSFORM_ELASTIC_SOURCE_DETECT_CANDIDATES=(
                "filebeat.cisco_asa.default,filebeat.cisco_ftd.default"
            ),
        )

        appconfig.render(crud, settings)

        assert _env_file(settings, f"{ELASTIC}-syslog").read_text() == (
            "DFE_TRANSFORM_ELASTIC_SOURCE_DETECT_CANDIDATES="
            "filebeat.cisco_asa.default,filebeat.cisco_ftd.default\n"
            "DFE_TRANSFORM_ELASTIC_SOURCE_DETECT_FALLBACK=filebeat.cisco_ios.default\n"
            "DFE_TRANSFORM_ELASTIC_SOURCE_DETECT_UNMATCHED=fallback\n"
            "DFE_TRANSFORM_ELASTIC_SOURCE_MODE=agentless\n"
        )

    def test_each_instance_writes_the_file_its_own_container_reads(self, crud, tmp_path):
        # One shared file per app would hand every source the last one written.
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "crowdstrike-eu", extraEnv__DFE_VRL_REGION="eu")
        _deploy(crud, VRL, "crowdstrike-us", extraEnv__DFE_VRL_REGION="us")

        rendered = {r.container: r for r in appconfig.render(crud, settings)}

        assert _env_file(settings, f"{VRL}-crowdstrike-eu").read_text() == "DFE_VRL_REGION=eu\n"
        assert _env_file(settings, f"{VRL}-crowdstrike-us").read_text() == "DFE_VRL_REGION=us\n"
        assert not _env_file(settings, VRL).exists()
        assert rendered[f"{VRL}-crowdstrike-eu"].custom_env_changed

    def test_a_leftover_app_level_file_from_before_per_instance_env_is_emptied(
        self, crud, tmp_path
    ):
        # v1.20.6-v1.22.0 wrote every instance's keys into this name, and a
        # generated Compose instance still extends the base service that reads it.
        settings = _settings(tmp_path)
        leftover = _env_file(settings, VRL)
        leftover.parent.mkdir(parents=True, exist_ok=True)
        leftover.write_text("OLD_INSTANCE_KEY=leaked\n", encoding="utf-8")
        _deploy(crud, VRL, "crowdstrike-eu", extraEnv__DFE_VRL_REGION="eu")

        appconfig.render(crud, settings)

        assert leftover.read_text() == ""

    def test_a_deleted_instance_takes_its_env_file_with_it(self, crud, tmp_path):
        # The file can hold the source's credentials, and no container reads it any more.
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "crowdstrike-eu", extraEnv__DFE_VRL_REGION="eu")
        gone = _deploy(crud, VRL, "crowdstrike-us", extraEnv__DFE_VRL_REGION="us")
        appconfig.render(crud, settings)
        assert _env_file(settings, f"{VRL}-crowdstrike-us").is_file()

        crud.delete(instances.HELMVARS_CLASS, gone.overlay_name, ACTOR, message="test: rm")
        appconfig.render(crud, settings)

        assert not _env_file(settings, f"{VRL}-crowdstrike-us").exists()
        assert _env_file(settings, f"{VRL}-crowdstrike-eu").read_text() == "DFE_VRL_REGION=eu\n"

    def test_an_env_file_that_cannot_be_removed_is_named_and_the_render_goes_on(
        self, crud, tmp_path, captured_logs
    ):
        if os.geteuid() == 0:
            pytest.skip("root removes a file from a read-only directory")
        settings = _settings(tmp_path)
        _deploy(crud, VRL, "crowdstrike-eu", extraEnv__DFE_VRL_REGION="eu")
        gone = _deploy(crud, VRL, "crowdstrike-us", extraEnv__DFE_VRL_REGION="us")
        appconfig.render(crud, settings)
        crud.delete(instances.HELMVARS_CLASS, gone.overlay_name, ACTOR, message="test: rm")
        env_dir = Path(settings.deployment.app_env_dir)
        env_dir.chmod(0o500)

        try:
            appconfig.render(crud, settings)
        finally:
            env_dir.chmod(0o700)

        leftover = f"{VRL}-crowdstrike-us{appconfig.CUSTOM_ENV_SUFFIX}"
        assert _env_file(settings, f"{VRL}-crowdstrike-us").is_file()
        assert any(line.startswith("WARNING ") and leftover in line for line in captured_logs)
        assert not _app_dir(settings, VRL, "crowdstrike-us").exists()

    def test_an_index_line_that_is_no_instance_name_removes_nothing(self, crud, tmp_path):
        settings = _settings(tmp_path)
        bystander = _env_file(settings, f"{VRL}-Not-An-Instance")
        bystander.parent.mkdir(parents=True)
        bystander.write_text("KEY=value\n", encoding="utf-8")
        _index(settings, VRL).write_text("Not-An-Instance\n", encoding="utf-8")

        appconfig.render(crud, settings)

        assert bystander.read_text() == "KEY=value\n"

    def test_the_file_is_readable_by_its_group_and_nobody_else(self, crud, tmp_path):
        # Compose reads env_file as the operator who runs it, not as the engine.
        settings = _settings(tmp_path)
        _deploy(crud, LOADER, extraEnv__DFE_LOADER_TOKEN="hunter2")

        appconfig.render(crud, settings)

        assert _env_file(settings, LOADER).stat().st_mode & 0o777 == 0o640

    def test_a_restrictive_umask_does_not_take_the_group_read_away(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, LOADER, extraEnv__DFE_LOADER_TOKEN="hunter2")

        previous = os.umask(0o077)
        try:
            appconfig.render(crud, settings)
        finally:
            os.umask(previous)

        assert _env_file(settings, LOADER).stat().st_mode & 0o777 == 0o640

    def test_the_file_takes_the_group_of_the_directory_it_sits_in(self, crud, tmp_path):
        settings = _settings(tmp_path)
        env_dir = Path(settings.deployment.app_env_dir)
        env_dir.mkdir(parents=True)
        other = next((g for g in os.getgroups() if g != env_dir.stat().st_gid), None)
        if other is None:
            pytest.skip("this process holds no second group to give the directory")
        os.chown(env_dir, -1, other)
        _deploy(crud, LOADER, extraEnv__DFE_LOADER_TOKEN="hunter2")

        appconfig.render(crud, settings)

        assert _env_file(settings, LOADER).stat().st_gid == other

    def test_a_file_written_owner_only_is_widened_and_recreated(self, crud, tmp_path):
        # An earlier engine wrote this file 0600, which Compose run by anyone else cannot read.
        settings = _settings(tmp_path)
        _deploy(crud, LOADER, extraEnv__DFE_LOADER_HOUSE_KEY="kept")
        appconfig.render(crud, settings)
        env_file = _env_file(settings, LOADER)
        env_file.chmod(0o600)

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert env_file.stat().st_mode & 0o777 == 0o640
        assert rendered[LOADER].restart_hint == f"recreate required: make apply SERVICES={LOADER}"

    def test_a_directory_group_the_engine_does_not_hold_is_named_with_the_fix(
        self, tmp_path, captured_logs
    ):
        # Only root can make a directory with a foreign group, so borrow a writable ancestor.
        mine = {os.getegid(), *os.getgroups()}
        foreign = next(
            (
                p
                for p in tmp_path.parents
                if p.stat().st_gid not in mine and os.access(p, os.W_OK | os.X_OK)
            ),
            None,
        )
        if os.geteuid() == 0 or foreign is None:
            pytest.skip("no writable directory here has a group this process lacks")
        settings = _settings(tmp_path, app_env_dir=str(foreign))
        service = f"dfe-test-{uuid.uuid4().hex}"
        written = foreign / f"{service}{appconfig.CUSTOM_ENV_SUFFIX}"

        try:
            changed = appconfig.write_custom_env(settings, service, {"KEY": "value"})
        finally:
            written.unlink(missing_ok=True)
            written.with_name(f".{written.name}.tmp").unlink(missing_ok=True)

        assert changed
        warning = [line for line in captured_logs if line.startswith("WARNING ")]
        assert any("cannot take its directory's group" in line for line in warning)
        assert any("group_add" in line for line in warning)

    def test_a_bool_is_spelled_the_way_an_app_parses_one(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, LOADER, extraEnv__DFE_LOADER_VERBOSE=True)

        appconfig.render(crud, settings)

        assert _env_file(settings, LOADER).read_text() == "DFE_LOADER_VERBOSE=true\n"

    def test_a_deployment_that_names_no_directory_writes_nothing(self, crud, tmp_path):
        settings = _settings(tmp_path, app_env_dir="")
        _deploy(crud, LOADER, extraEnv__DFE_LOADER_HOUSE_KEY="kept")

        appconfig.render(crud, settings)

        assert list(tmp_path.glob(f"**/*{appconfig.CUSTOM_ENV_SUFFIX}")) == []

    def test_an_env_change_needs_a_recreate_rather_than_a_restart(self, crud, tmp_path):
        # Compose reads env_file at up time, so `restart` would keep the old set.
        settings = _settings(tmp_path)
        appconfig.render(crud, settings)
        _deploy(crud, LOADER, extraEnv__DFE_LOADER_HOUSE_KEY="kept")

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert rendered[LOADER].custom_env_changed
        assert rendered[LOADER].restart_hint == f"recreate required: make apply SERVICES={LOADER}"

    def test_an_unchanged_block_asks_for_nothing(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, LOADER, extraEnv__DFE_LOADER_HOUSE_KEY="kept")
        appconfig.render(crud, settings)

        again = {r.service: r for r in appconfig.render(crud, settings)}

        assert not again[LOADER].custom_env_changed
        assert again[LOADER].restart_hint == ""


class TestWhatTakingTheChangeCosts:
    def test_an_unchanged_render_reports_no_change_and_no_restart(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, RECEIVER)
        appconfig.render(crud, settings)

        again = {r.service: r for r in appconfig.render(crud, settings)}

        assert not again[RECEIVER].changed
        assert not again[RECEIVER].restart_required

    def test_a_hot_app_takes_its_config_change_where_it_stands(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, RECEIVER, config__routing__default_source="main")

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert rendered[RECEIVER].changed
        assert not rendered[RECEIVER].restart_required
        assert rendered[RECEIVER].restart_hint == ""

    def test_a_new_destination_reloads_into_a_running_receiver(self, crud, tmp_path):
        # The receiver's reload builds a sink for a destination added later.
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__routing__default_source="main")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(
            doc,
            "config.destinations.named.transform",
            {"grpc": {"endpoint": "http://dfe-transform-vrl-auth:6000"}},
        )
        _put(crud, app, doc)

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert not rendered[RECEIVER].restart_required

    def test_a_restart_path_deep_in_a_block_the_receiver_reloads(self, crud, tmp_path):
        # The DLQ sits under the routing block the app rebuilds, and is still
        # built once at startup.
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__routing__default_source="main")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(doc, "config.routing.dlq.mode", "file")
        _put(crud, app, doc)

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert rendered[RECEIVER].restart_required

    @pytest.mark.parametrize(
        ("path", "value", "restarts"),
        [
            ("config.server.ip_filter.mode", "allowlist", True),
            ("config.server.rate_limit.enabled", True, True),
            ("config.server.max_body_size", 1024, True),
            ("config.server.auth.mode", "bearer", False),
            ("config.splunk_hec.auth.mode", "bearer", False),
            ("config.grpc.auth.mode", "bearer", True),
            ("config.otlp.auth.mode", "bearer", True),
            ("config.grpc.auth.bearer.refresh_interval_secs", 5, False),
            ("config.health.enabled", False, True),
            ("config.one_way_udp.enabled", True, True),
            ("config.kafka_in.topics", ["events"], True),
            ("config.relay.path", "/var/spool/relay", True),
        ],
    )
    def test_a_listener_setting_restarts_the_receiver_only_where_it_binds_it(
        self, crud, tmp_path, path, value, restarts
    ):
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__routing__default_source="main")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(doc, path, value)
        _put(crud, app, doc)

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert rendered[RECEIVER].restart_required is restarts

    @pytest.mark.parametrize(
        ("started", "steps"),
        [
            ("none", [("mode", "bearer"), ("mode", "none")]),
            ("bearer", [("mode", "none"), ("mode", "bearer")]),
            ("none", [("mode", "bearer"), ("bearer.refresh_interval_secs", 5)]),
        ],
        ids=["on-then-back-off", "off-then-back-on", "edited-while-pending"],
    )
    def test_a_change_to_a_pending_auth_switch_still_waits_on_a_restart(
        self, crud, tmp_path, started, steps
    ):
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__grpc__auth__mode=started)
        appconfig.render(crud, settings)

        for key, value in steps:
            doc = instances.read_overlay(crud, app)
            set_path(doc, f"config.grpc.auth.{key}", value)
            _put(crud, app, doc)
            rendered = {r.service: r for r in appconfig.render(crud, settings)}

            assert rendered[RECEIVER].restart_required
            assert "grpc" in appconfig.listener_restarts(settings)

    def test_a_restart_replaced_since_it_was_read_is_not_dropped(self, crud, tmp_path):
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__grpc__auth__mode="none")
        appconfig.render(crud, settings)
        read = []
        for key, value in [("mode", "bearer"), ("bearer.refresh_interval_secs", 5)]:
            doc = instances.read_overlay(crud, app)
            set_path(doc, f"config.grpc.auth.{key}", value)
            _put(crud, app, doc)
            appconfig.render(crud, settings)
            read.append(appconfig.listener_restarts(settings))

        appconfig.drop_listener_restarts(settings, read[0])
        kept = appconfig.listener_restarts(settings)
        appconfig.drop_listener_restarts(settings, read[1])

        assert kept == read[1]
        assert appconfig.listener_restarts(settings) == {}

    def test_a_restart_is_recorded_before_the_config_that_needs_it(
        self, crud, tmp_path, monkeypatch
    ):
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__grpc__auth__mode="none")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(doc, "config.grpc.auth.mode", "bearer")
        _put(crud, app, doc)
        real = appconfig._atomic_write

        def stop_at_the_config(path, content):
            if path.name != ".listener-restarts.yaml":
                raise OSError("stopped")
            real(path, content)

        monkeypatch.setattr(appconfig, "_atomic_write", stop_at_the_config)
        with pytest.raises(appconfig.AppConfigError, match="dfe-receiver"):
            appconfig.render(crud, settings)

        assert "grpc" in appconfig.listener_restarts(settings)

    @pytest.mark.parametrize("writer", ["drop", "render"])
    def test_a_writer_of_the_restart_record_waits_for_its_holder(self, crud, tmp_path, writer):
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__grpc__auth__mode="none")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(doc, "config.grpc.auth.mode", "bearer")
        _put(crud, app, doc)
        target, args = {
            "drop": (appconfig.drop_listener_restarts, (settings, {})),
            "render": (appconfig.render, (crud, settings)),
        }[writer]
        writing = threading.Thread(target=target, args=args)

        with appconfig._restarts_held(appconfig._out_root(settings)):
            writing.start()
            writing.join(1)
            waited = writing.is_alive()
        writing.join(5)

        assert waited
        assert not writing.is_alive()

    def test_a_filesystem_that_refuses_the_lock_costs_no_render(self, crud, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__grpc__auth__mode="none")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(doc, "config.grpc.auth.mode", "bearer")
        _put(crud, app, doc)

        def refuse(_handle, _operation):
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(appconfig.fcntl, "flock", refuse)
        appconfig.render(crud, settings)
        taken = appconfig.listener_restarts(settings)
        appconfig.drop_listener_restarts(settings, taken)

        assert "grpc" in taken
        assert appconfig.listener_restarts(settings) == {}

    @pytest.mark.parametrize("since", ["soon", "[1]"], ids=["not-a-number", "a-list"])
    def test_a_restart_record_with_no_time_reads_as_none(self, tmp_path, since):
        settings = _settings(tmp_path)
        out_root = appconfig._out_root(settings)
        out_root.mkdir(parents=True, exist_ok=True)
        (out_root / ".listener-restarts.yaml").write_text(
            f"grpc: {{since: {since}, command: up, telemetry_name: r}}\n",
            encoding="utf-8",
        )

        assert appconfig.listener_restarts(settings) == {}

    @pytest.mark.parametrize(
        ("previous", "after"),
        [("{}\n", {"a": {"b": {"c": 1}}}), ("a: {b: {c: 1}}\n", {})],
        ids=["added", "removed"],
    )
    def test_a_reloaded_key_leaves_no_emptied_section_behind(self, previous, after):
        app = dataclasses.replace(
            descriptor(RECEIVER), restart_paths=("config.a",), reload_paths=("config.a.b.c",)
        )

        assert not appconfig._rebinds(app, previous, after)

    def test_a_routing_change_is_still_taken_where_it_stands(self, crud, tmp_path):
        # The router is rebuilt in place, so the restart paths leave it hot.
        settings = _settings(tmp_path)
        app = _deploy(crud, RECEIVER, config__routing__default_source="main")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(doc, "config.routing.default_source", "elsewhere")
        _put(crud, app, doc)

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert rendered[RECEIVER].changed
        assert not rendered[RECEIVER].restart_required
        assert rendered[RECEIVER].restart_hint == ""

    def test_a_previous_render_that_no_longer_parses_counts_as_a_change(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _deploy(crud, RECEIVER, config__routing__default_source="main")
        appconfig.render(crud, settings)
        target = _app_dir(settings, RECEIVER) / descriptor(RECEIVER).config_file
        target.write_text("destinations: [unclosed\n", encoding="utf-8")

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert rendered[RECEIVER].restart_required

    def test_the_loader_is_told_to_watch_the_file_rendered_for_it(self, crud, tmp_path):
        # dfe-loader's watcher ships off. Without this key a change reported as
        # needing no restart is never read.
        settings = _settings(tmp_path)
        _deploy(crud, LOADER)

        appconfig.render(crud, settings)

        assert _rendered(settings, LOADER)["hot_reload"] == {"enabled": True}

    def test_a_loader_the_deployment_pins_is_restarted_for_a_change(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _base(settings, LOADER, "hot_reload:\n  enabled: false\n")
        app = _deploy(crud, LOADER)
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(doc, "config.routing.default_table", "elsewhere")
        _put(crud, app, doc)

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert _rendered(settings, LOADER)["hot_reload"] == {"enabled": False}
        assert rendered[LOADER].restart_hint == f"make apply SERVICES={LOADER}"

    @pytest.mark.parametrize(
        ("apply_command", "expected"),
        [
            # A checkout applies it through make.
            ("", f"make apply SERVICES={VRL}-filebeat"),
            # A published install has no Makefile, so it names its own command.
            (
                "docker compose -f oci://example/dfe:compose up -d --force-recreate {service}",
                "docker compose -f oci://example/dfe:compose up -d "
                f"--force-recreate {VRL}-filebeat",
            ),
        ],
    )
    def test_a_startup_bound_app_names_the_command_that_applies_it(
        self, crud, tmp_path, apply_command, expected
    ):
        settings = _settings(tmp_path)
        settings.deployment.apply_command = apply_command
        app = _deploy(crud, VRL, "filebeat")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        set_path(doc, "config.sink.topic", "elsewhere")
        _put(crud, app, doc)

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert rendered[VRL].restart_required
        # The container carrying this instance, not the app: a per-config app has
        # one per source, so the app's own name would restart the wrong one.
        assert rendered[VRL].restart_hint == expected
        assert appconfig.restart_hints(list(rendered.values())) == [rendered[VRL].restart_hint]

    def test_the_first_render_of_a_stack_asks_for_no_restart(self, crud, tmp_path):
        # Nothing is reading a directory this render created, so a fresh stack
        # must not hand its operator five restart commands before it has started.
        settings = _settings(tmp_path)

        rendered = appconfig.render(crud, settings)

        assert [r.service for r in rendered if r.changed]
        assert appconfig.restart_hints(rendered) == []

    def test_a_new_instance_names_the_container_to_bring_up(self, crud, tmp_path):
        # There is no container for it yet, so a restart would apply to nothing.
        settings = _settings(tmp_path)
        appconfig.render(crud, settings)
        _deploy(crud, VRL, "filebeat")

        rendered = {r.container: r for r in appconfig.render(crud, settings)}

        assert rendered[f"{VRL}-filebeat"].restart_hint == (
            f"recreate required: make apply SERVICES={VRL}-filebeat"
        )

    def test_a_rolled_file_set_needs_a_restart_even_on_a_hot_app(self, crud, tmp_path):
        # dfe-transform-vector reloads its config in place and still compiles its
        # programs once, which is why the two reload facts are separate.
        settings = _settings(tmp_path)
        service = "dfe-transform-vector"
        app = _deploy(crud, service, "filebeat")
        appconfig.render(crud, settings)
        doc = instances.read_overlay(crud, app)
        files.upsert_file(doc, file_set(service, "enrichment"), "t.csv", "a\n1\n")
        _put(crud, app, doc)

        rendered = {r.service: r for r in appconfig.render(crud, settings)}

        assert rendered[service].restart_required


def _damage(crud, app) -> None:
    """Commit *app*'s overlay as a file that does not load."""
    crud.repo.publish({instances.overlay_file(crud, app): "config: {\n"}, "test: damage")


class TestAFileThatDoesNotLoad:
    @pytest.mark.parametrize(
        "body", [b"a: \xff\n", b"a: 2020-99-99\n", b"[not a mapping]\n"], ids=repr
    )
    def test_a_base_config_costs_only_its_own_app_the_render(self, crud, tmp_path, body):
        settings = _settings(tmp_path)
        (Path(settings.deployment.app_config_base_dir) / f"{LOADER}.yaml").write_bytes(body)
        _deploy(crud, RECEIVER)
        _deploy(crud, LOADER)
        written: list[appconfig.RenderedApp] = []

        with pytest.raises(appconfig.AppConfigError, match=f"for {LOADER}$"):
            appconfig.render(crud, settings, into=written)

        assert RECEIVER in [r.service for r in written]
        assert (_app_dir(settings, RECEIVER) / descriptor(RECEIVER).config_file).is_file()

    def test_an_overlay_costs_only_its_own_instance_the_render(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _damage(crud, _deploy(crud, VRL, "accprune"))
        _deploy(crud, VRL, "edge")

        with pytest.raises(appconfig.AppConfigError, match=VRL):
            appconfig.render(crud, settings)

        assert (_app_dir(settings, VRL, "edge") / descriptor(VRL).config_file).is_file()
        assert _index(settings, VRL).read_text(encoding="utf-8") == "accprune\nedge\n"

    @pytest.mark.parametrize("body", [b"a: \xff\n", b"a: 2020-99-99\n"], ids=repr)
    def test_a_damaged_previous_render_is_replaced(self, crud, tmp_path, body):
        settings = _settings(tmp_path)
        _deploy(crud, RECEIVER, config__grpc__auth__mode="bearer")
        appconfig.render(crud, settings)
        target = _app_dir(settings, RECEIVER) / descriptor(RECEIVER).config_file
        target.write_bytes(body)

        appconfig.render(crud, settings)

        assert _rendered(settings, RECEIVER)["grpc"]["auth"]["mode"] == "bearer"

    def test_an_overlay_costs_no_other_source_of_the_shared_container(self, crud, tmp_path):
        settings = _settings(tmp_path)
        damaged = _fetch(crud, "github-releases")
        gone = _fetch(crud, "crates")
        appconfig.render(crud, settings)
        _damage(crud, damaged)
        crud.delete(instances.HELMVARS_CLASS, gone.overlay_name, ACTOR, message="test: rm")
        _fetch(crud, "wikipedia")

        with pytest.raises(appconfig.AppConfigError, match=FETCHER):
            appconfig.render(crud, settings)

        assert _rendered(settings, FETCHER)["sources"]["rest"] == {
            name: {"topic": name} for name in ("github-releases", "wikipedia")
        }

    @pytest.mark.parametrize(
        "newcomer",
        [{"config__sources__okta__topic": "okta-b"}, {"config__org_id": "globex"}],
        ids=["the-same-flat-family", "other-shared-settings"],
    )
    def test_a_newcomer_never_replaces_what_a_damaged_overlay_runs(self, crud, tmp_path, newcomer):
        settings = _settings(tmp_path)
        damaged = _deploy(crud, FETCHER, "okta-a", config__sources__okta__topic="okta-a")
        appconfig.render(crud, settings)
        before = _rendered(settings, FETCHER)
        _damage(crud, damaged)
        _deploy(crud, FETCHER, "okta-b", **newcomer)

        with pytest.raises(appconfig.AppConfigError, match=FETCHER):
            appconfig.render(crud, settings)

        assert _rendered(settings, FETCHER) == before

    def test_a_damaged_rendered_file_is_written_again(self, crud, tmp_path):
        settings = _settings(tmp_path)
        app = _deploy(crud, VRL, "edge", extraEnv__KEY="1")
        doc = instances.read_overlay(crud, app)
        files.upsert_file(doc, file_set(VRL, "transforms"), "a.vrl", ".a = 1\n")
        _put(crud, app, doc)
        appconfig.render(crud, settings)
        rendered = [
            _env_file(settings, f"{VRL}-edge"),
            _app_dir(settings, VRL, "edge") / "transforms" / "a.vrl",
            _index(settings, VRL),
        ]
        whole = [path.read_bytes() for path in rendered]
        for path in rendered:
            path.write_bytes(b"\xff\n")

        appconfig.render(crud, settings)

        assert [path.read_bytes() for path in rendered] == whole

    def test_another_instances_overlay_does_not_stop_a_fit_check(self, crud, tmp_path):
        settings = _settings(tmp_path)
        _damage(crud, _fetch(crud, "github-releases"))
        app = _fetch(crud, "wikipedia")
        doc = instances.read_overlay(crud, app)

        refusal = appconfig.shared_refusal(crud, descriptor(FETCHER), "wikipedia", doc, settings)

        assert refusal == ""


class TestARenderThatMayNotPrune:
    def test_it_keeps_the_file_of_an_app_this_clone_has_no_overlay_for(self, crud, tmp_path):
        settings = _settings(tmp_path)
        target = _app_dir(settings, RECEIVER) / descriptor(RECEIVER).config_file
        target.parent.mkdir(parents=True)
        target.write_text("kept: true\n", encoding="utf-8")

        appconfig.render(crud, settings, prune=False)

        assert _rendered(settings, RECEIVER) == {"kept": True}

    @pytest.mark.parametrize(
        ("ran", "ours"),
        [
            ({"config__org_id": "acme"}, {"config__org_id": "globex"}),
            ({}, {"extraEnv__KEY": "1"}),
        ],
        ids=["another-org", "an-added-variable"],
    )
    def test_it_keeps_the_shared_file_rather_than_move_a_source_to_other_settings(
        self, crud, tmp_path, ran, ours
    ):
        settings = _settings(tmp_path)
        unseen = _fetch(crud, "github-releases", **ran)
        appconfig.render(crud, settings)
        before = _rendered(settings, FETCHER)
        crud.delete(instances.HELMVARS_CLASS, unseen.overlay_name, ACTOR, message="test: drop")
        _fetch(crud, "wikipedia", **ours)

        with pytest.raises(appconfig.AppConfigError, match=FETCHER):
            appconfig.render(crud, settings, prune=False)

        assert _rendered(settings, FETCHER) == before


def test_a_restart_is_dated_from_when_the_config_is_out(crud, tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    app = _deploy(crud, RECEIVER, config__grpc__auth__mode="none")
    appconfig.render(crud, settings)
    doc = instances.read_overlay(crud, app)
    set_path(doc, "config.grpc.auth.mode", "bearer")
    _put(crud, app, doc)
    real = appconfig._atomic_write
    published: list[float] = []

    def write(path, content):
        real(path, content)
        if path.name == descriptor(RECEIVER).config_file:
            published.append(time.time())

    monkeypatch.setattr(appconfig, "_atomic_write", write)

    appconfig.render(crud, settings)

    assert appconfig.listener_restarts(settings)["grpc"].since >= published[0]


@pytest.mark.parametrize("overrides", [{"server": {"port": 1}}, "text"], ids=repr)
def test_compose_reads_no_config_overrides(crud, tmp_path, overrides):
    settings = _settings(tmp_path)
    app = _deploy(crud, RECEIVER, configOverrides=overrides, config__server__port=8080)
    appconfig.render(crud, settings)

    held = appconfig.delivered_configs(crud, settings, app)

    assert [config["config"]["server"]["port"] for config in held] == [8080, 8080]


def test_a_ca_file_is_named_where_the_render_puts_it(crud, tmp_path):
    settings = _settings(tmp_path)
    app = instances.instance_of(RECEIVER, "default")
    doc = instances.initial_overlay(app)
    wec = file_set(RECEIVER, "wec")
    files.upsert_file(doc, wec, "site.pem", "pem\n")
    own = [f"{wec.mount_path}/by-hand.pem", "/etc/tls/other.pem"]
    identity = {"credential": "north", "ca_files": [f"{wec.mount_path}/site.pem", *own]}
    set_path(doc, "config.wec.listeners", [{"identities": [identity]}])
    _put(crud, app, doc)

    appconfig.render(crud, settings)

    [listener] = _rendered(settings, RECEIVER)["wec"]["listeners"]
    assert listener["identities"][0]["ca_files"] == [f"{MOUNT}/{RECEIVER}/wec/site.pem", *own]
    assert (_app_dir(settings, RECEIVER) / "wec" / "site.pem").read_text() == "pem\n"
