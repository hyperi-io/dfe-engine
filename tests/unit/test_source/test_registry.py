"""Tests for SourceRegistry -- CRUD, validation, round-trip."""

from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.schema.schema_builder_v2 import SchemaBuildResult
from dfe_engine.source.deployment import SourceDeploymentStore, artifact_from_build
from dfe_engine.source.models import Source, SourceFetcher, SourceWriteRequest
from dfe_engine.source.registry import (
    SourceChangedError,
    SourceMatchConflictError,
    SourceNotFoundError,
    SourceRegistry,
    SourceReservedTableError,
    SourceRuleError,
    SourceUnreadableError,
    SourceValidationError,
)
from dfe_engine.yaml_utils import yaml_load
from tests.support.present import present


@pytest.fixture
def sources_dir(tmp_path):
    """Create a temporary sources directory."""
    d = tmp_path / "sources"
    d.mkdir()
    return d


@pytest.fixture
def registry(sources_dir) -> Iterator[SourceRegistry]:
    """Create a fresh SourceRegistry for each test."""
    reg = SourceRegistry(
        sources_directory=sources_dir,
        writable=True,
        refresh_interval=0,
    )
    yield reg
    reg.close()


@pytest.fixture
def direct_deployment(monkeypatch):
    """Stand the save path on a brokerless deployment, as slim and mesh are.

    The save reads the process-wide settings, and a source may name only the
    transport the deployment carries, so a direct case has to say which
    deployment it is being saved on.
    """
    from dfe_engine.settings import DFESettings

    settings = DFESettings(env="dev", transport={"default": "direct", "bus_present": False})
    monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: settings)


def _make_source(name: str, match_value: str | None = None, **kwargs) -> Source:
    """Helper to create a Source with minimal fields."""
    data = {"source": name, **kwargs}
    if match_value:
        data["match"] = {"field": "tags.collector.type", "value": match_value}
    return Source.model_validate(data)


# A fetcher on its own topic needs a schema to save, because deploy refuses one without.
OWN_TABLE = {"meta_schema": "meta/syslog"}


def _routing_fetcher(target: str = "okta-alerts") -> Source:
    """A fetched source whose alert records belong to *target*."""
    return Source.model_validate(
        {
            "source": "okta-audit",
            "schema": OWN_TABLE,
            "fetcher": {
                "source_type": "okta",
                "config": {},
                "routes": [{"match": {"field": "eventType", "value": "alert"}, "source": target}],
            },
        }
    )


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


class TestCRUD:
    def test_save_and_get(self, registry: SourceRegistry):
        source = _make_source("filebeat", match_value="filebeat")
        registry.save_source(source)

        loaded = registry.get_source("filebeat")
        assert loaded.source == "filebeat"
        assert present(loaded.match).value == "filebeat"

    def test_save_writes_versioned_yaml(self, registry: SourceRegistry, sources_dir):
        registry.save_source(
            {
                "source": "versioned-src",
                "display_name": "Versioned",
                "match": {"field": "tags.type", "value": "versioned"},
                "schema": {"ttl_days": 30},
            }
        )
        data = yaml_load(sources_dir / "versioned-src.yaml")
        assert "deployed_version" not in data
        assert data["current"] == "1.0.0"
        assert "1.0.0" in data["versions"]
        assert data["versions"]["1.0.0"]["schema"]["ttl_days"] == 30
        assert "header" not in data

    def test_save_from_dict(self, registry: SourceRegistry):
        registry.save_source(
            {
                "source": "syslog",
                "match": {"field": "tags.type", "value": "syslog"},
                "schema": {"ttl_days": 30},
            }
        )
        loaded = registry.get_source("syslog")
        assert loaded.source == "syslog"
        assert loaded.schema_config.ttl_days == 30

    def test_get_not_found(self, registry: SourceRegistry):
        with pytest.raises(SourceNotFoundError):
            registry.get_source("nonexistent")

    def test_update(self, registry: SourceRegistry):
        source = _make_source("filebeat", match_value="filebeat")
        registry.save_source(source)

        updated = _make_source(
            "filebeat",
            match_value="filebeat",
            description="Updated description",
        )
        registry.save_source(updated)

        loaded = registry.get_source("filebeat")
        assert loaded.description == "Updated description"

    def test_delete(self, registry: SourceRegistry):
        source = _make_source("filebeat", match_value="filebeat")
        registry.save_source(source)
        assert registry.source_exists("filebeat")

        registry.delete_source("filebeat")
        assert not registry.source_exists("filebeat")

    def test_a_delete_never_takes_a_source_changed_since_it_was_read(
        self, registry: SourceRegistry
    ):
        read = registry.save_source(_make_source("filebeat", match_value="filebeat"))
        edited = registry.save_source(read.model_copy(update={"description": "Mine now"}))

        with pytest.raises(SourceChangedError):
            registry.delete_source("filebeat", expect=read)
        assert registry.get_source("filebeat").description == "Mine now"

        registry.delete_source("filebeat", expect=edited)
        assert not registry.source_exists("filebeat")

    def test_delete_nonexistent(self, registry: SourceRegistry):
        # Should not raise
        registry.delete_source("nonexistent")

    def test_a_path_names_no_source_to_read_or_delete(
        self, registry: SourceRegistry, tmp_path: Path
    ):
        outside = tmp_path / "outside.yaml"
        outside.write_text("source: outside\n", encoding="utf-8")
        name = str(tmp_path / "outside")

        registry.delete_source(name)

        assert not registry.source_exists(name)
        assert outside.is_file()

    def test_source_exists(self, registry: SourceRegistry):
        assert not registry.source_exists("filebeat")
        registry.save_source(_make_source("filebeat", match_value="filebeat"))
        assert registry.source_exists("filebeat")


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


class TestList:
    def test_list_empty(self, registry: SourceRegistry):
        assert registry.list_sources() == []

    def test_list_multiple(self, registry: SourceRegistry):
        registry.save_source(_make_source("filebeat", match_value="filebeat"))
        registry.save_source(_make_source("syslog", match_value="syslog"))

        sources = registry.list_sources()
        names = {s["source"] for s in sources}
        assert names == {"filebeat", "syslog"}

    def test_list_enabled_only(self, registry: SourceRegistry):
        registry.save_source(_make_source("filebeat", match_value="filebeat"))
        registry.save_source(_make_source("disabled-src", match_value="disabled", enabled=False))

        all_sources = registry.list_sources()
        assert len(all_sources) == 2

        enabled_sources = registry.list_sources(enabled_only=True)
        assert len(enabled_sources) == 1
        assert enabled_sources[0]["source"] == "filebeat"

    def test_an_unreadable_source_is_left_out_and_blocks_nothing(
        self, registry: SourceRegistry, sources_dir
    ):
        registry.save_source(_make_source("filebeat", match_value="filebeat"))
        registry.save_source(_make_source("broken", match_value="syslog"))
        (sources_dir / "broken.yaml").write_text(
            "source: broken\nstate: paused\n", encoding="utf-8"
        )
        registry._require_store()._refresh_all()

        with pytest.raises(SourceUnreadableError, match="'broken' can't be read: state: ") as read:
            registry.get_source("broken")
        assert "paused" not in str(read.value)
        assert [s["source"] for s in registry.list_sources()] == ["filebeat"]
        assert [s.source for s in registry.get_all_sources()] == ["filebeat"]
        registry.save_source(_make_source("syslog", match_value="syslog"))
        registry.save_source(_make_source("broken", match_value="mended"))
        assert registry.get_source("broken").enabled

    @pytest.mark.parametrize("text", ["source: [", "- a"])
    def test_a_file_that_never_parsed_is_stored_not_absent(self, sources_dir, text: str):
        (sources_dir / "broken.yaml").write_text(text, encoding="utf-8")
        registry = SourceRegistry(sources_directory=sources_dir, writable=True)
        try:
            assert registry.stored_names() == ["broken"]
            assert registry.source_exists("broken")
            with pytest.raises(SourceUnreadableError, match="'broken' can't be read"):
                registry.get_source("broken")
            assert registry.get_all_sources() == []
        finally:
            registry.close()

    @pytest.mark.parametrize(
        ("text", "named"),
        [
            ("source: broken\nmatch: {field: a, value: b}\nversions: [1]\n", "versions"),
            ("source: broken\ntransform: {}\nversions: 5\n", "versions"),
            (
                "source: broken\nmatch: {field: a, value: b}\n"
                "transform: {engine: elastic, conf: {since: 2026-01-01}}\n",
                "conf",
            ),
        ],
    )
    def test_a_wrongly_shaped_collection_stops_only_its_own_source(
        self, registry: SourceRegistry, sources_dir, text: str, named: str
    ):
        registry.save_source(_make_source("filebeat", match_value="filebeat"))
        (sources_dir / "broken.yaml").write_text(text, encoding="utf-8")
        registry._require_store()._refresh_all()

        assert [s.source for s in registry.get_all_sources()] == ["filebeat"]
        with pytest.raises(SourceUnreadableError, match=f"'broken' can't be read: .*{named}"):
            registry.get_source("broken")

    def test_a_file_that_declares_another_source_is_not_read_as_either(
        self, registry: SourceRegistry, sources_dir
    ):
        registry.save_source(_make_source("filebeat", match_value="filebeat"))
        text = (sources_dir / "filebeat.yaml").read_text(encoding="utf-8")
        (sources_dir / "copied.yaml").write_text(text, encoding="utf-8")
        registry._require_store()._refresh_all()

        with pytest.raises(SourceUnreadableError, match=r"'copied' can't be read: .*'filebeat'"):
            registry.get_source("copied")
        assert [s.source for s in registry.get_all_sources()] == ["filebeat"]

    def test_get_all_sources(self, registry: SourceRegistry):
        registry.save_source(_make_source("a", match_value="a"))
        registry.save_source(_make_source("b", match_value="b"))

        sources = registry.get_all_sources()
        assert len(sources) == 2
        assert all(isinstance(s, Source) for s in sources)

    def test_get_all_sources_states_filter(self, registry: SourceRegistry):
        """Tri-state filter: DDL compile wants active+dormant, routing wants active."""
        registry.save_source(_make_source("act", match_value="act", state="active"))
        registry.save_source(_make_source("dor", match_value="dor", state="dormant"))
        registry.save_source(_make_source("dis", match_value="dis", state="disabled"))

        ddl_set = {s.source for s in registry.get_all_sources(states=("active", "dormant"))}
        assert ddl_set == {"act", "dor"}

        routing_set = {s.source for s in registry.get_all_sources(states=("active",))}
        assert routing_set == {"act"}

        # compat: enabled_only == active only
        assert {s.source for s in registry.get_all_sources(enabled_only=True)} == {"act"}

    def test_dormant_match_still_conflicts(self, registry: SourceRegistry):
        """A dormant source holds its receiver match (it may activate later)."""
        registry.save_source(_make_source("dor", match_value="shared", state="dormant"))
        with pytest.raises(SourceMatchConflictError):
            registry.save_source(_make_source("act", match_value="shared", state="active"))

    def test_every_match_operator_saves_as_a_receiver_rule(self, registry: SourceRegistry):
        includes = Source.model_validate(
            {"source": "has-op", "match": {"field": "f", "operator": "includes", "value": "v"}}
        )
        registry.save_source(includes)
        assert present(registry.get_source("has-op").match).operator == "includes"

    def test_a_when_the_receiver_refuses_is_refused_at_the_function(self, registry: SourceRegistry):
        when = 'message.matches("^a")'
        with pytest.raises(SourceRuleError) as caught:
            registry.save_source(Source.model_validate({"source": "regex", "when": when}))

        [problem] = caught.value.problems
        assert problem.field == "when"
        assert "matches()" in problem.detail
        assert problem.span is not None
        assert when[problem.span[0] : problem.span[1]] == "matches"
        assert not registry.source_exists("regex")

    def test_disabled_source_with_a_refused_when_saves(self, registry: SourceRegistry):
        """Disabling is how an operator retires a source the receiver would refuse."""
        retired = Source.model_validate(
            {"source": "regex", "state": "disabled", "when": 'message.matches("^a")'}
        )
        registry.save_source(retired)
        assert registry.get_source("regex").state == "disabled"

    def test_always_is_reserved_for_the_main_source(self, registry: SourceRegistry):
        """It matches every record, so on any other source it would shadow the rest."""
        greedy = Source.model_validate(
            {"source": "greedy", "match": {"field": "_source", "operator": "always"}}
        )
        with pytest.raises(SourceValidationError, match="reserved for the 'main' source"):
            registry.save_source(greedy)

    @pytest.mark.parametrize("name", ["dlq", "detection", "repository", "main"])
    def test_a_source_named_after_a_core_table_is_refused(
        self, registry: SourceRegistry, name: str
    ):
        """Its table would be the core table, so its rows would land in dead letters, detections or the landing table."""
        with pytest.raises(SourceReservedTableError, match="which the core schema owns"):
            registry.save_source(
                Source.model_validate(
                    {
                        "source": name,
                        "match": {"field": "_source", "operator": "equals", "value": name},
                    }
                )
            )
        assert not registry.source_exists(name)

    def test_the_main_source_may_match_everything(self, registry: SourceRegistry):
        """The landing table is refused to an operator, so ``main`` is written by the core reconcile."""
        registry.save_source(
            Source.model_validate(
                {"source": "main", "match": {"field": "_source", "operator": "always"}}
            ),
            core_reconcile=True,
        )
        assert present(registry.get_source("main").match).operator == "always"

    def test_a_fetcher_route_may_not_name_its_own_source(self, registry: SourceRegistry):
        looping = Source.model_validate(
            {
                "source": "okta",
                "fetcher": {
                    "source_type": "okta",
                    "routes": [{"match": {"field": "eventType", "value": "x"}, "source": "okta"}],
                },
            }
        )
        with pytest.raises(SourceValidationError, match="names its own source"):
            registry.save_source(looping)

    def test_a_fetcher_on_its_own_topic_with_no_schema_is_refused(self, registry: SourceRegistry):
        """Deploy refuses a version with no schema, so the save names both ways out instead."""
        schemaless = Source.model_validate(
            {"source": "okta-audit", "fetcher": {"source_type": "okta", "topic": "own"}}
        )

        with pytest.raises(SourceValidationError) as refusal:
            registry.save_source(schemaless)

        # The console's own labels, since the console shows this message as it stands.
        message = str(refusal.value)
        assert "'okta-audit'" in message
        assert "Topic to 'Shared table'" in message
        assert "Meta Schema" in message
        assert "meta_schema" not in message

    def test_the_default_topic_is_its_own_so_it_is_refused_too(self, registry: SourceRegistry):
        bare = Source.model_validate({"source": "okta-audit", "fetcher": {"source_type": "okta"}})

        with pytest.raises(SourceValidationError, match="own topic"):
            registry.save_source(bare)

    def test_a_fetcher_on_the_main_topic_with_no_schema_saves_and_is_deployed(
        self, registry: SourceRegistry
    ):
        created = registry.create_source_from_write(
            SourceWriteRequest(
                source="okta-audit", fetcher=SourceFetcher(source_type="okta", topic="main")
            )
        )

        assert created.deployed_version == created.current

    def test_the_write_path_refuses_it_too(self, registry: SourceRegistry):
        with pytest.raises(SourceValidationError, match="own topic"):
            registry.create_source_from_write(
                SourceWriteRequest(
                    source="okta-audit", fetcher=SourceFetcher(source_type="okta", topic="own")
                )
            )

        with pytest.raises(SourceNotFoundError):
            registry.get_source("okta-audit")

    @pytest.mark.parametrize(
        "schema",
        [
            {"meta_schema": "meta/syslog"},
            {"derived_schema": "okta-audit"},
            {"additional_fields": "extra/okta"},
        ],
        ids=["meta_schema", "derived_schema", "additional_fields"],
    )
    def test_a_fetcher_on_its_own_topic_with_a_schema_saves(
        self, registry: SourceRegistry, schema: dict
    ):
        owned = Source.model_validate(
            {
                "source": "okta-audit",
                "fetcher": {"source_type": "okta", "topic": "own"},
                "schema": schema,
            }
        )

        registry.save_source(owned)

        fetcher = registry.get_source("okta-audit").fetcher
        assert fetcher is not None
        assert fetcher.topic == "own"

    def test_a_stored_source_in_that_state_is_refused_on_its_next_save(
        self, registry: SourceRegistry
    ):
        """A disabled source skips the gates, which is how an operator retires one."""
        stored = Source.model_validate(
            {
                "source": "okta-audit",
                "state": "disabled",
                "fetcher": {"source_type": "okta", "topic": "own"},
            }
        )
        registry.save_source(stored)

        with pytest.raises(SourceValidationError, match="own topic"):
            registry.save_source(
                registry.get_source("okta-audit").model_copy(update={"state": "active"})
            )

    def test_a_source_that_is_not_a_fetcher_needs_no_schema_to_save(self, registry: SourceRegistry):
        registry.save_source(_make_source("plain", match_value="plain"))

        assert registry.get_source("plain").fetcher is None

    def test_a_source_spanning_two_connector_types_is_refused(self, registry: SourceRegistry):
        """One source is one schema, so it is one type however many accounts it polls."""
        mixed = Source.model_validate(
            {
                "source": "okta-audit",
                "fetcher": {
                    "source_type": "okta",
                    "config": {
                        "connections": [
                            {"id": "tenant-a"},
                            {"id": "falcon", "type": "crowdstrike"},
                        ]
                    },
                },
            }
        )
        with pytest.raises(SourceValidationError, match="crowdstrike, okta") as refusal:
            registry.save_source(mixed)
        assert "'okta-audit'" in str(refusal.value)

    def test_one_type_across_several_connections_is_the_supported_shape(
        self, registry: SourceRegistry
    ):
        """Many accounts of one type land in the one table, which is the point."""
        many = Source.model_validate(
            {
                "source": "okta-audit",
                "schema": OWN_TABLE,
                "fetcher": {
                    "source_type": "okta",
                    "config": {
                        "connections": [
                            {"id": "tenant-a", "credential_secret": "vault:kv/data/a:token"},
                            {"id": "tenant-b", "credential_secret": "vault:kv/data/b:token"},
                            {"id": "tenant-c", "credential_secret": "vault:kv/data/c:token"},
                        ]
                    },
                },
            }
        )
        registry.save_source(many)

        assert len(present(registry.get_source("okta-audit").fetcher).config["connections"]) == 3

    def test_the_override_dial_lets_a_mixed_source_through(
        self, registry: SourceRegistry, monkeypatch
    ):
        """A deployment that knowingly wants a mixed fetcher gets one, and a warning."""
        from dfe_engine.settings import DFESettings
        from dfe_engine.source import alignment

        settings = DFESettings(env="dev", source={"allow_mixed_fetcher_types": True})
        monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: settings)
        warnings: list[dict] = []
        monkeypatch.setattr(
            alignment.logger, "warning", lambda message, **fields: warnings.append(fields)
        )

        mixed = Source.model_validate(
            {
                "source": "okta-audit",
                "schema": OWN_TABLE,
                "fetcher": {
                    "source_type": "okta",
                    "config": {"connections": [{"id": "falcon", "type": "crowdstrike"}]},
                },
            }
        )
        registry.save_source(mixed)

        assert present(registry.get_source("okta-audit").fetcher).source_type == "okta"
        assert warnings == [
            {
                "source": "okta-audit",
                "types": ["crowdstrike", "okta"],
                "setting": alignment.MIXED_TYPES_SETTING,
            }
        ]

    def test_an_engine_missing_required_arguments_is_refused(self, registry: SourceRegistry):
        bare = Source.model_validate(
            {
                "source": "collapsing",
                "match": {"field": "f", "value": "v"},
                "schema": {"engine": "CollapsingMergeTree"},
            }
        )
        with pytest.raises(SourceValidationError, match="requires arguments"):
            registry.save_source(bare)

    def test_an_engine_that_follows_its_argument_rule_saves(self, registry: SourceRegistry):
        registry.save_source(
            Source.model_validate(
                {
                    "source": "collapsing",
                    "match": {"field": "f", "value": "v"},
                    "schema": {"engine": "CollapsingMergeTree(sign)"},
                }
            )
        )
        assert registry.get_source("collapsing").schema_config.engine == "CollapsingMergeTree(sign)"

    def test_a_route_to_another_source_saves_before_that_source_exists(
        self, registry: SourceRegistry
    ):
        """A route may legitimately be written before its target. Compile checks it."""
        registry.save_source(
            Source.model_validate(
                {
                    "source": "okta",
                    "schema": OWN_TABLE,
                    "fetcher": {
                        "source_type": "okta",
                        "routes": [
                            {"match": {"field": "eventType", "value": "x"}, "source": "audit"}
                        ],
                    },
                }
            )
        )
        assert present(registry.get_source("okta").fetcher).routes[0].source == "audit"

    def test_archive_on_the_direct_transport_is_accepted(
        self, registry: SourceRegistry, direct_deployment
    ):
        # The archiver declares direct and a Push listener, so the save that once
        # named the refusal now lands the source.
        direct = Source.model_validate(
            {
                "source": "auth",
                "match": {"field": "_source", "value": "auth"},
                "transport": "direct",
                "archive": True,
            }
        )
        registry.save_source(direct)

        assert registry.get_source("auth").archive is True

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param(
                {"schema": OWN_TABLE, "fetcher": {"source_type": "okta", "config": {}}},
                id="fetcher",
            ),
            pytest.param(
                {
                    "schema": OWN_TABLE,
                    "fetcher": {"source_type": "okta", "config": {}},
                    "archive": True,
                },
                id="fetcher-archived",
            ),
            pytest.param(
                {
                    "match": {"field": "_source", "value": "auth"},
                    "transform": {"engine": "elastic"},
                },
                id="elastic-transform",
            ),
            pytest.param(
                {"match": {"field": "_source", "value": "auth"}, "transform": {"engine": "vrl"}},
                id="vrl-transform",
            ),
        ],
    )
    def test_a_source_needing_its_own_app_is_refused_on_direct_and_saves_on_the_bus(
        self, registry: SourceRegistry, direct_deployment, monkeypatch, fields
    ):
        body = {"source": "auth", **fields}
        with pytest.raises(SourceValidationError, match="Sources that need a per-source app"):
            registry.save_source(Source.model_validate({**body, "transport": "direct"}))

        assert not registry.source_exists("auth")

        from dfe_engine.settings import DFESettings

        bus = DFESettings(env="dev", transport={"default": "bus"})
        monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: bus)
        registry.save_source(Source.model_validate(body))

        assert registry.source_exists("auth")

    def test_a_receiver_only_source_saves_on_direct(
        self, registry: SourceRegistry, direct_deployment
    ):
        registry.save_source(
            Source.model_validate(
                {
                    "source": "auth",
                    "match": {"field": "_source", "value": "auth"},
                    "transport": "direct",
                }
            )
        )

        assert registry.get_source("auth").transport == "direct"

    def test_a_fetched_source_archived_on_the_bus_is_accepted(self, registry: SourceRegistry):
        registry.save_source(
            Source.model_validate(
                {
                    "source": "okta-audit",
                    "schema": OWN_TABLE,
                    "fetcher": {"source_type": "okta", "config": {}},
                    "transport": "bus",
                    "archive": True,
                }
            )
        )

        assert registry.get_source("okta-audit").archive is True

    def test_a_fetcher_route_into_an_archived_source_saves_on_the_bus(
        self, registry: SourceRegistry
    ):
        registry.save_source(_make_source("okta-alerts", match_value="okta-alerts", archive=True))

        registry.save_source(_routing_fetcher())

        assert present(registry.get_source("okta-audit").fetcher).routes[0].source == "okta-alerts"

    def test_disabling_is_the_exit_from_a_flow_the_deployment_cannot_run(
        self, registry: SourceRegistry
    ):
        stuck = Source.model_validate(
            {
                "source": "auth",
                "state": "disabled",
                "match": {"field": "_source", "value": "auth"},
                "transport": "direct",
                "archive": True,
            }
        )
        registry.save_source(stuck)
        assert registry.get_source("auth").state == "disabled"

    def test_disabled_releases_match(self, registry: SourceRegistry):
        registry.save_source(_make_source("dis", match_value="shared", state="disabled"))
        registry.save_source(_make_source("act", match_value="shared", state="active"))
        assert registry.get_source("act").state == "active"

    def test_get_all_sources_enabled_only(self, registry: SourceRegistry):
        registry.save_source(_make_source("a", match_value="a"))
        registry.save_source(_make_source("b", match_value="b", enabled=False))

        sources = registry.get_all_sources(enabled_only=True)
        assert len(sources) == 1
        assert sources[0].source == "a"


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class TestValidation:
    def test_invalid_source_name(self, registry: SourceRegistry):
        with pytest.raises(SourceValidationError):
            registry.save_source({"source": "INVALID-NAME"})

    def test_match_conflict(self, registry: SourceRegistry):
        registry.save_source(_make_source("filebeat", match_value="fb"))

        with pytest.raises(SourceMatchConflictError) as exc_info:
            registry.save_source(_make_source("another-source", match_value="fb"))
        assert exc_info.value.conflicting_source == "filebeat"
        assert exc_info.value.source == "another-source"

    def test_match_conflict_same_source_ok(self, registry: SourceRegistry):
        """Updating the same source should not conflict with itself."""
        source = _make_source("filebeat", match_value="fb")
        registry.save_source(source)
        # Save again (update) -- should not raise
        registry.save_source(source)

    def test_match_conflict_disabled_ok(self, registry: SourceRegistry):
        """Disabled sources don't participate in match conflict checks."""
        registry.save_source(_make_source("filebeat", match_value="fb", enabled=False))
        # Same match value but first source is disabled -- should be OK
        registry.save_source(_make_source("another", match_value="fb"))


# ---------------------------------------------------------------------------
# Round-trip
# ---------------------------------------------------------------------------


class TestRoundTrip:
    def test_save_load_full_source(self, registry: SourceRegistry):
        source = Source.model_validate(
            {
                "source": "crowdstrike-edr",
                "display_name": "CrowdStrike EDR",
                "description": "CrowdStrike Falcon EDR telemetry",
                "enabled": True,
                "header": {"type": "timeseries", "version": "1.0.0"},
                "match": {"field": "tags.vendor", "value": "crowdstrike"},
                "schema": {
                    "meta_schema": "security_edr_crowdstrike",
                    "meta_schema_version": "1.0.0",
                    "ttl_days": 365,
                    "engine": "ReplacingMergeTree",
                },
                "transform": {
                    "engine": "vector",
                    "config_file": "/etc/vector/crowdstrike.yaml",
                    "env": {"CS_API_KEY": "secret"},
                    "files": ["/data/enrichment/geo.mmdb"],
                },
                "views": [
                    {
                        "standard": "sigma",
                        "taxonomy": "windows",
                        "custom_mappings": {
                            "CommandLine": "command_line",
                            "ParentCommandLine": "parent_cmd",
                        },
                    }
                ],
            }
        )

        registry.save_source(source)
        loaded = registry.get_source("crowdstrike-edr")

        assert loaded.source == source.source
        assert loaded.display_name == source.display_name
        assert loaded.description == source.description
        assert loaded.enabled == source.enabled
        assert loaded.header.type == source.header.type
        assert present(loaded.match).field == present(source.match).field
        assert present(loaded.match).value == present(source.match).value
        assert loaded.schema_config.meta_schema == source.schema_config.meta_schema
        assert loaded.schema_config.ttl_days == source.schema_config.ttl_days
        assert loaded.schema_config.engine == source.schema_config.engine
        assert present(loaded.transform).engine == present(source.transform).engine
        assert present(loaded.transform).config_file == present(source.transform).config_file
        assert loaded.fetcher is None
        assert (
            present(loaded.view_for("sigma")).taxonomy == present(source.view_for("sigma")).taxonomy
        )
        assert (
            present(loaded.view_for("sigma")).custom_mappings
            == present(source.view_for("sigma")).custom_mappings
        )

    def test_save_load_fetcher_source(self, registry: SourceRegistry):
        source = Source.model_validate(
            {
                "source": "crowdstrike-edr",
                "schema": OWN_TABLE,
                "fetcher": {
                    "source_type": "crowdstrike",
                    "topic": "own",
                    "config": {
                        "credential_secret": "vault:secret/crowdstrike:client_secret",
                        "services": [{"name": "alerts"}],
                        "interval_secs": 60,
                    },
                },
            }
        )

        registry.save_source(source)
        loaded = registry.get_source("crowdstrike-edr")

        assert loaded.origin == "fetcher"
        assert loaded.match is None
        assert present(loaded.fetcher).source_type == "crowdstrike"
        assert present(loaded.fetcher).config == present(source.fetcher).config
        assert registry.list_sources()[0]["origin"] == "fetcher"
        assert registry.list_sources()[0]["current_table_topic_type"] == "own"

    def test_a_save_judges_the_flow_of_the_version_it_writes(
        self, registry: SourceRegistry, monkeypatch
    ):
        """A deployed source switching transform is checked on the new one, as an undeployed source is."""
        from dfe_engine.source import flow

        seen: list[str | None] = []
        real = flow.resolve_flow

        def spy(source, settings, *args, **kwargs):
            seen.append(source.transform.engine if source.transform else None)
            return real(source, settings, *args, **kwargs)

        monkeypatch.setattr(flow, "resolve_flow", spy)
        match = {"field": "f", "value": "v"}
        schema = {"meta_schema": "meta/a", "meta_schema_version": "1.0.0"}

        registry.save_source(
            {
                "source": "switching",
                "match": match,
                "deployed_version": "1.0.0",
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {"date_time": "2026-01-01", "match": match, "schema": schema},
                    "2.0.0": {
                        "date_time": "2026-01-02",
                        "match": match,
                        "schema": schema,
                        "transform": {"engine": "vrl"},
                    },
                },
            }
        )

        assert seen
        assert set(seen) == {"vrl"}

    def test_update_draft_drops_stale_source_build(self, registry: SourceRegistry, tmp_path):
        store = SourceDeploymentStore(
            builds_dir=tmp_path / "builds",
            plans_dir=tmp_path / "plans",
            deploys_dir=tmp_path / "deploys",
        )
        registry.save_source(
            {
                "source": "draft-src",
                "match": {"field": "f", "value": "v"},
                "deployed_version": "1.0.0",
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date_time": "2026-01-01",
                        "match": {"field": "f", "value": "v"},
                        "schema": {"meta_schema": "meta/a", "meta_schema_version": "1.0.0"},
                    },
                    "2.0.0": {
                        "date_time": "2026-01-02",
                        "match": {"field": "f", "value": "v"},
                        "schema": {"meta_schema": "meta/a", "meta_schema_version": "1.0.0"},
                    },
                },
            }
        )
        source = registry.get_source("draft-src")
        store.save_build(
            artifact_from_build(
                SchemaBuildResult(
                    source_name="draft-src",
                    columns=[],
                    create_table_ddl="CREATE TABLE t",
                ),
                version="2.0.0",
            ),
            source,
        )
        registry.update_source_from_write(
            "draft-src",
            SourceWriteRequest.model_validate(
                {
                    "match": {"field": "f", "value": "v"},
                    "schema": {
                        "meta_schema": "meta/b",
                        "meta_schema_version": "1.0.0",
                    },
                }
            ),
            deployment_store=store,
        )
        assert store.load_build("draft-src", "2.0.0") is None
        assert store.load_build("draft-src", "1.0.0") is None

    def test_update_pre_deploy_drops_stale_source_build(self, registry: SourceRegistry, tmp_path):
        store = SourceDeploymentStore(
            builds_dir=tmp_path / "builds",
            plans_dir=tmp_path / "plans",
            deploys_dir=tmp_path / "deploys",
        )
        registry.save_source(
            {
                "source": "pre-deploy",
                "match": {"field": "f", "value": "v"},
                "deployed_version": None,
                "current": "1.0.0",
                "versions": {
                    "1.0.0": {
                        "date_time": "2026-01-01",
                        "match": {"field": "f", "value": "v"},
                        "schema": {"meta_schema": "meta/a", "meta_schema_version": "1.0.0"},
                    }
                },
            }
        )
        source = registry.get_source("pre-deploy")
        store.save_build(
            artifact_from_build(
                SchemaBuildResult(
                    source_name="pre-deploy",
                    columns=[],
                    create_table_ddl="CREATE TABLE t",
                ),
                version="1.0.0",
            ),
            source,
        )
        registry.update_source_from_write(
            "pre-deploy",
            SourceWriteRequest.model_validate(
                {
                    "match": {"field": "f", "value": "v"},
                    "schema": {
                        "meta_schema": "meta/b",
                        "meta_schema_version": "1.0.0",
                    },
                }
            ),
            deployment_store=store,
        )
        assert store.load_build("pre-deploy", "1.0.0") is None

    @pytest.mark.parametrize("standard", ["nosuch", "cim"])
    def test_a_draft_build_goes_only_after_the_save(
        self, registry: SourceRegistry, tmp_path, monkeypatch, standard
    ):
        store = SourceDeploymentStore(
            builds_dir=tmp_path / "builds",
            plans_dir=tmp_path / "plans",
            deploys_dir=tmp_path / "deploys",
        )
        source = registry.save_source(_make_source("draft", "draft"))
        build = SchemaBuildResult(
            source_name="draft", columns=[], create_table_ddl="CREATE TABLE t"
        )
        store.save_build(artifact_from_build(build, version="1.0.0"), source)
        stored: list[int] = []

        def fail(*_args: object, **_kwargs: object) -> None:
            stored.append(len(registry.get_source("draft").views))
            raise PermissionError("read-only")

        monkeypatch.setattr(store, "delete_build", fail)
        write = {"match": {"field": "_table", "value": "draft"}, "views": [{"standard": standard}]}

        refused = (
            pytest.raises(SourceValidationError, match="nosuch")
            if standard == "nosuch"
            else nullcontext()
        )
        with refused:
            registry.update_source_from_write("draft", write, deployment_store=store)

        assert stored == ([] if standard == "nosuch" else [1])


class TestViewStandards:
    """A source takes any standard a field map exists for, and no other."""

    @pytest.fixture
    def operator_maps(self, tmp_path, monkeypatch) -> None:
        from dfe_engine.settings import DFESettings, FieldMapSettings

        (tmp_path / "maps" / "acme").mkdir(parents=True)
        (tmp_path / "maps" / "acme" / "_default.yaml").write_text(
            "standard: acme\nmappings:\n  who: user_name\n", encoding="utf-8"
        )
        settings = DFESettings(
            env="dev", fieldmap=FieldMapSettings(fieldmaps_dir=str(tmp_path / "maps"))
        )
        monkeypatch.setattr("dfe_engine.settings.get_settings", lambda: settings)

    @pytest.mark.parametrize("view", [{"standard": "acme"}, {"standard": "cim"}, {}])
    def test_a_standard_with_a_map_saves(self, registry, operator_maps, view):
        source = _make_source("viewed", "viewed", views=[view])

        assert registry.save_source(source).source == "viewed"

    def test_an_unknown_standard_is_refused_with_the_known_names(self, registry, operator_maps):
        source = _make_source("viewed", "viewed", views=[{"standard": "nosuch"}])

        with pytest.raises(SourceValidationError, match="Known: acme,"):
            registry.save_source(source)

    def test_a_deploy_is_refused_ahead_of_its_ddl_once_the_map_is_gone(
        self, registry, operator_maps, tmp_path
    ):
        source = registry.save_source(
            _make_source("viewed", "viewed", views=[{"standard": "acme"}])
        )
        registry.refuse_bound_deploy(source, source.current)
        (tmp_path / "maps" / "acme" / "_default.yaml").unlink()

        with pytest.raises(SourceValidationError, match="'acme'"):
            registry.refuse_bound_deploy(source, source.current)
        assert registry.refuse_cut_off_deploy(source, source.current).deployed_version
        # One already recorded is not saved again, so nothing would refuse it.
        recorded = source.model_copy(update={"deployed_version": source.current})
        registry.refuse_bound_deploy(recorded, source.current)

    @pytest.mark.parametrize(("home", "held"), [(None, False), ("acme", True)])
    def test_an_unread_credential_file_holds_a_change_of_home(
        self, registry, monkeypatch, home, held
    ):
        tenancy = Tenancy(home=home, unreadable_credentials=frozenset({"north"}))
        monkeypatch.setattr("dfe_engine.source.registry._tenancy_reader", lambda: tenancy)
        polled = SimpleNamespace(fetcher_orgs=lambda: {""})
        monkeypatch.setattr(registry, "_stored_sources", lambda: iter([("polled", polled)]))

        refusal = pytest.raises(UnreadableResourceError) if held else nullcontext()
        with refusal:
            registry.refuse_home_change("beta")

    def test_the_default_and_its_own_name_are_one_view(self, registry, operator_maps):
        source = _make_source("viewed", "viewed", views=[{}, {"standard": "ecs"}])

        with pytest.raises(SourceValidationError, match="two views"):
            registry.save_source(source)
