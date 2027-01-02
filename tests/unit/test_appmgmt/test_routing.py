#  Project:      dfe-engine
#  File:         tests/unit/test_appmgmt/test_routing.py
#  Purpose:      Tests for delivering source-derived routing into an overlay
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Routing is derived, so the overlay is compared to the sources, never trusted.

The regression these guard is the one found in the field: a deployed receiver
whose config was an empty document, running on built-in defaults while every
source rule ever defined was ignored.

The compiled blocks are asserted as EXACT dicts per origin, per transport, and
with and without a transform, because the whole point of compiling is that a
source definition alone decides where its records go. The tenancy blocks are
asserted the same way, because a wrong one lands a record in another org.
"""

import contextlib
import copy
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from dfe_engine.appmgmt import catalogue, contract, instances, routing
from dfe_engine.gitcrud.engine import get_path, set_path
from dfe_engine.hunts.customers import hunt_tenant_ids
from dfe_engine.hunts.hunt_output import tenant_condition
from dfe_engine.hunts.rule_compiler import compile_hunt_queries
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleRegistry
from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.orgs.models import Org
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.orgs.tenant_scope import tenant_ids_by_org
from dfe_engine.services.registry import judge_config
from dfe_engine.settings import WecSettings
from dfe_engine.source.alignment import MixedConnectorTypesError
from dfe_engine.source.models import Source

from .conftest import FakeRegistry, deployment

# No org and no ingest credential, as a fresh deployment starts.
NO_TENANCY = Tenancy()

# Two tenant-fenced orgs, one with a tenant id of its own, and a credential binding both.
TENANCY = Tenancy(
    orgs=(
        Org(name="default", org_ids=["default"]),
        Org(name="acme", org_ids=["acme-prod", "acme-dev"]),
        Org(name="beta"),
    ),
    credentials=(
        IngestCredential(
            name="acme-agents",
            org="acme",
            orgs=["acme", "beta"],
            default_org="acme",
            listeners=["http", "otlp"],
        ),
        IngestCredential(
            name="beta-hec", org="beta", orgs=["beta"], default_org="beta", listeners=["splunk_hec"]
        ),
    ),
)

# TENANCY with a remote site's credential beside the other two.
WITH_A_SITE = replace(
    TENANCY,
    credentials=(
        *TENANCY.credentials,
        IngestCredential.model_validate(
            {
                "name": "north",
                "org": "acme",
                "listeners": ["http"],
                "relay": {"writes": [{"org": "acme", "sources": ["filebeat"]}]},
            }
        ),
    ),
)

RECEIVER = "dfe-receiver"
LOADER = "dfe-loader"
FETCHER = "dfe-fetcher"
VRL = "dfe-transform-vrl"
ARCHIVER = "dfe-archiver"
# Carries no records at all, so nothing about it is derived from the sources.
UI = "dfe-ui"

LOADER_ENDPOINT = "http://dfe-loader:6000"

EMITTED = Path(__file__).parents[2] / "fixtures" / "contract"
"""The contracts each app emitted, as a deployment mounts them."""


def _accepted(app: str, config: dict[str, Any]) -> dict[str, Any]:
    """``config``, once the app's emitted schema has found no value in it that it refuses."""
    schema = json.loads((EMITTED / app / contract.SCHEMA_FILE).read_text())
    emitted = contract.AppContract(
        service=app, available=True, source=contract.ContractSource.MOUNT, schema=schema
    )
    assert judge_config(emitted, config).errors == []
    return config


ARCHIVER_ENDPOINT = "http://dfe-archiver:6000"

# Read off the shipped manifest, so a family added there is covered without an edit here.
FLAT_FETCHER_FAMILIES = sorted(
    set(catalogue.descriptor(FETCHER).source_types)
    - catalogue.descriptor(FETCHER).keyed_source_types
)


def _matched(name: str = "auth", **fields):
    from dfe_engine.source.models import Source

    doc: dict = {
        "source": name,
        "state": "active",
        "match": {"field": "_json.app", "operator": "equals", "value": name},
        **fields,
    }
    return Source.model_validate(doc)


def _fetched(name: str = "okta-audit", **fields):
    from dfe_engine.source.models import Source

    doc: dict = {
        "source": name,
        "state": "active",
        "fetcher": {
            "source_type": "okta",
            "config": {"tenant_url": "https://example.okta.com"},
            **fields.pop("fetcher", {}),
        },
        **fields,
    }
    return Source.model_validate(doc)


def _routed_into(target):
    """A fetched source whose alert records belong to *target*, beside it."""
    route = {"match": {"field": "event.kind", "value": "alert"}, "source": target.source}
    return FakeRegistry([_fetched(fetcher={"routes": [route]}), target])


@pytest.fixture
def source_registry():
    """One receiver-matched source, as the shipped filebeat flow uses."""
    return FakeRegistry([_matched("filebeat")])


@pytest.fixture
def fetched_registry():
    return FakeRegistry([_fetched(), _matched("filebeat")])


@pytest.fixture
def overlay():
    return instances.initial_overlay(instances.instance_of(RECEIVER, "default"))


class TestManifest:
    def test_the_receiver_owns_its_rules_bindings_destinations_and_listener_auth(self):
        app = catalogue.descriptor(RECEIVER)
        assert app.has_compiled_routing is True
        assert app.routing_compiler == "receiver"
        assert app.routing_paths == {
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

    def test_the_loader_declares_its_own(self):
        app = catalogue.descriptor(LOADER)
        assert (app.routing_compiler, app.routing_paths) == (
            "loader",
            {
                "routing": "config.routing",
                "capture": "config.metadata.table_capture_modes",
            },
        )

    def test_the_fetcher_owns_what_it_polls_where_it_sends_and_their_org(self):
        app = catalogue.descriptor(FETCHER)
        assert app.routing_is_per_instance is True
        assert app.routing_paths == {
            "sources": "config.sources",
            "output": "config.output",
            "org_id": "config.org_id",
            "default_org_id": "config.default_org_id",
        }

    def test_a_transform_is_instance_routed_like_a_fetcher(self):
        app = catalogue.descriptor(VRL)
        assert (app.routing_compiler, app.routing_is_per_instance) == ("transform", True)
        assert {"source", "sink"} <= set(app.routing_paths)

    def test_the_archiver_owns_the_topics_it_reads(self):
        app = catalogue.descriptor(ARCHIVER)
        assert (app.routing_compiler, app.routing_paths) == (
            "archiver",
            {"topics": "config.kafka.topics"},
        )

    def test_an_app_without_derived_routing_says_so(self):
        assert catalogue.descriptor(UI).has_compiled_routing is False

    def test_every_declared_compiler_is_implemented(self):
        # A manifest naming a compiler the engine does not have would fail at
        # request time on a deployed cluster, which is the worst place to find it.
        declared = {
            app.routing_compiler for app in catalogue.APP_CATALOGUE.values() if app.routing_compiler
        }
        assert declared <= set(routing.compilers())

    def test_every_declared_variant_path_lands_in_a_derived_block(self):
        for app in catalogue.APP_CATALOGUE.values():
            if app.variant_path:
                assert app.block_for(app.variant_path)[0] in app.routing_paths


class TestStatus:
    def test_an_empty_overlay_is_absent_not_merely_drifted(
        self, overlay, source_registry, settings
    ):
        app = catalogue.descriptor(RECEIVER)
        found = routing.status(app, overlay, source_registry, settings, tenancy=NO_TENANCY)
        assert found.absent is True
        assert found.drift is True

    def test_a_synced_overlay_reports_neither(self, overlay, source_registry, settings):
        app = catalogue.descriptor(RECEIVER)
        assert routing.sync(app, overlay, source_registry, settings, tenancy=NO_TENANCY) is True
        found = routing.status(app, overlay, source_registry, settings, tenancy=NO_TENANCY)
        assert (found.drift, found.absent) == (False, False)

    def test_a_hand_edit_over_derived_routing_is_drift(self, overlay, source_registry, settings):
        app = catalogue.descriptor(RECEIVER)
        routing.sync(app, overlay, source_registry, settings, tenancy=NO_TENANCY)
        overlay["config"]["routing"]["default_source"] = "hand_edited"
        assert routing.status(app, overlay, source_registry, settings, tenancy=NO_TENANCY).drift

    def test_a_hand_edit_over_the_destinations_is_drift(self, overlay, source_registry, settings):
        app = catalogue.descriptor(RECEIVER)
        routing.sync(app, overlay, source_registry, settings, tenancy=NO_TENANCY)
        overlay["config"]["destinations"]["default"] = "loader"
        found = routing.status(app, overlay, source_registry, settings, tenancy=NO_TENANCY)
        assert found.drift is True
        assert routing.sync(app, overlay, source_registry, settings, tenancy=NO_TENANCY) is True
        assert overlay["config"]["destinations"]["default"] == "kafka"

    def test_a_hand_edited_binding_is_drift_and_is_put_back(
        self, overlay, source_registry, settings
    ):
        # A binding typed in by hand would land a credential's records in an org
        # its owner never bound, so the sync takes it back out.
        app = catalogue.descriptor(RECEIVER)
        routing.sync(app, overlay, source_registry, settings, tenancy=TENANCY)
        overlay["config"]["ingest_bindings"]["credentials"]["beta-hec"]["orgs"].append("acme-prod")

        assert routing.status(app, overlay, source_registry, settings, tenancy=TENANCY).drift
        assert routing.sync(app, overlay, source_registry, settings, tenancy=TENANCY) is True
        assert overlay["config"]["ingest_bindings"]["credentials"]["beta-hec"]["orgs"] == ["beta"]

    def test_a_credential_change_alone_is_drift(self, overlay, source_registry, settings):
        app = catalogue.descriptor(RECEIVER)
        routing.sync(app, overlay, source_registry, settings, tenancy=NO_TENANCY)

        assert routing.status(app, overlay, source_registry, settings, tenancy=TENANCY).drift

    def test_syncing_twice_is_not_a_change(self, overlay, source_registry, settings):
        app = catalogue.descriptor(RECEIVER)
        assert routing.sync(app, overlay, source_registry, settings, tenancy=NO_TENANCY) is True
        assert routing.sync(app, overlay, source_registry, settings, tenancy=NO_TENANCY) is False

    def test_a_receiver_compiled_with_no_tenancy_fails_rather_than_dropping_bindings(
        self, overlay, source_registry, settings
    ):
        # A caller that forgot the tenancy would otherwise sync every binding away.
        app = catalogue.descriptor(RECEIVER)
        with pytest.raises(routing.TenancyNotGivenError):
            routing.sync(app, overlay, source_registry, settings)

    def test_an_app_without_derived_routing_refuses(self, source_registry, settings):
        with pytest.raises(routing.RoutingNotCompiledError):
            routing.compile_for(catalogue.descriptor(UI), source_registry, settings)

    def test_a_block_the_compile_stops_emitting_is_removed(self, settings, direct_settings):
        # Moving a source between transports must not leave the other
        # transport's keys beside the new ones.
        app = catalogue.descriptor(FETCHER)
        doc = instances.initial_overlay(instances.instance_of(FETCHER, "okta-audit"))
        routing.apply(app, doc, {"sources": {"okta": {}}, "output": {"type": "kafka"}})
        routing.apply(app, doc, {"sources": {"okta": {}}})
        assert "output" not in doc["config"]


class TestRelaySettings:
    """What the receiver has set while a remote site's credential exists, and whose value wins."""

    DURABLE = "config.routing.dlq.file_durable"
    ACKNOWLEDGED = "config.server.acknowledgements.enabled"
    OTLP_ACKNOWLEDGED = "config.otlp.acknowledgements.enabled"

    def _held(self, doc: dict) -> tuple[Any, Any, Any]:
        durable, http = get_path(doc, self.DURABLE), get_path(doc, self.ACKNOWLEDGED)
        return durable, http, get_path(doc, self.OTLP_ACKNOWLEDGED)

    @pytest.mark.parametrize(
        ("tenancy", "held"),
        [
            pytest.param(WITH_A_SITE, (True, True, True), id="a-site"),
            pytest.param(TENANCY, (None, None, None), id="no-site"),
            pytest.param(
                replace(WITH_A_SITE, relays_read=False),
                (None, None, None),
                id="a-receiver-with-no-relay",
            ),
        ],
    )
    def test_each_is_set_only_for_a_site_the_receiver_reads(
        self, overlay, source_registry, settings, tenancy, held
    ):
        app = catalogue.descriptor(RECEIVER)
        routing.sync(app, overlay, source_registry, settings, tenancy=tenancy)

        assert self._held(overlay) == held
        assert not routing.status(app, overlay, source_registry, settings, tenancy=tenancy).drift

    @pytest.mark.parametrize("service", [RECEIVER, LOADER])
    @pytest.mark.parametrize("tenancy", [TENANCY, WITH_A_SITE], ids=["no-site", "a-site"])
    def test_a_sync_keeps_the_operator_s_own_values(
        self, source_registry, settings, service, tenancy
    ):
        app = catalogue.descriptor(service)
        doc = instances.initial_overlay(instances.instance_of(service, "default"))
        own = {"file_durable": False, "file_max_bytes": 65536}
        set_path(doc, "config.routing", {"default_source": "by_hand", "dlq": {**own, "mode": None}})
        set_path(doc, self.ACKNOWLEDGED, False)
        set_path(doc, self.OTLP_ACKNOWLEDGED, False)

        assert routing.sync(app, doc, source_registry, settings, tenancy=tenancy) is True
        assert get_path(doc, "config.routing.dlq") == own
        assert get_path(doc, "config.routing.default_source") != "by_hand"
        assert get_path(doc, self.ACKNOWLEDGED) is False
        assert get_path(doc, self.OTLP_ACKNOWLEDGED) is False
        assert routing.sync(app, doc, source_registry, settings, tenancy=tenancy) is False

    @pytest.mark.parametrize("path", [ACKNOWLEDGED, OTLP_ACKNOWLEDGED])
    def test_an_acknowledgements_value_alone_is_not_routing(
        self, overlay, source_registry, settings, path
    ):
        set_path(overlay, path, False)
        app = catalogue.descriptor(RECEIVER)
        found = routing.status(app, overlay, source_registry, settings, tenancy=TENANCY)

        assert (found.absent, found.deployed) == (True, {})

    @pytest.mark.parametrize(
        ("target", "base", "held"),
        [
            ("docker", "routing: {dlq: {file_durable: false}}", (None, True, True)),
            ("docker", "server: {acknowledgements: {enabled: false}}", (True, None, True)),
            ("docker", "otlp: {acknowledgements: {enabled: false}}", (True, True, None)),
            ("docker", "server: {port: 8080}", (True, True, True)),
            ("docker", "[not a mapping]", (None, None, None)),
            ("docker", "server: {", (None, None, None)),
            ("kubernetes", "routing: {dlq: {file_durable: false}}", (True, True, True)),
        ],
    )
    def test_a_key_the_compose_base_config_sets_is_left_to_it(
        self, overlay, source_registry, settings, tmp_path, target, base, held
    ):
        (tmp_path / f"{RECEIVER}.yaml").write_text(base, encoding="utf-8")
        settings.deployment.target = target
        settings.deployment.app_config_dir = str(tmp_path / "rendered")
        settings.deployment.app_config_base_dir = str(tmp_path)
        app = catalogue.descriptor(RECEIVER)
        routing.sync(app, overlay, source_registry, settings, tenancy=WITH_A_SITE)

        assert self._held(overlay) == held

    def test_each_stays_when_the_last_site_goes(self, overlay, source_registry, settings):
        app = catalogue.descriptor(RECEIVER)
        routing.sync(app, overlay, source_registry, settings, tenancy=WITH_A_SITE)
        assert routing.sync(app, overlay, source_registry, settings, tenancy=TENANCY) is True

        assert self._held(overlay) == (True, True, True)
        assert not routing.status(app, overlay, source_registry, settings, tenancy=TENANCY).drift

    @pytest.mark.parametrize("block", sorted(routing.ACKNOWLEDGEMENTS_BLOCKS))
    def test_a_manifest_with_no_acknowledgements_path_loses_that_block_alone(
        self, source_registry, settings, block
    ):
        app = catalogue.descriptor(RECEIVER)
        paths = {k: v for k, v in app.routing_paths.items() if k != block}
        blocks = routing.compile_for(
            replace(app, routing_paths=paths), source_registry, settings, tenancy=WITH_A_SITE
        )

        assert routing.ACKNOWLEDGEMENTS_BLOCKS.keys() - blocks.keys() == {block}
        assert blocks["routing"]["dlq"] == {"file_durable": True}


class TestUnknownCompiler:
    def test_an_unknown_compiler_raises_rather_than_returning_nothing(
        self, source_registry, settings
    ):
        app = replace(catalogue.descriptor(RECEIVER), routing_compiler="nonexistent")
        with pytest.raises(routing.UnknownRoutingCompilerError):
            routing.compile_for(app, source_registry, settings)

    def test_a_block_the_manifest_gives_no_path_is_refused(self, source_registry, settings):
        app = replace(catalogue.descriptor(RECEIVER), routing_paths={"routing": "config.routing"})
        with pytest.raises(catalogue.CatalogueError, match="destinations"):
            routing.compile_for(app, source_registry, settings, tenancy=NO_TENANCY)

    @pytest.mark.parametrize("declared", [True, False])
    def test_a_manifest_with_no_windows_paths_loses_those_blocks_alone(
        self, source_registry, settings, declared
    ):
        settings.ingest.wec = WecSettings(cert_file="/c.pem", key_file="/k.pem")
        row = {"ca_files": ["/ca.pem"], "names": ["*.acme.example"]}
        windows = IngestCredential.model_validate(
            {"name": "w", "org": "beta", "orgs": ["beta"], "default_org": "beta", "wec": row}
        )
        tenancy = replace(TENANCY, credentials=(*TENANCY.credentials, windows))
        app = catalogue.descriptor(RECEIVER)
        if not declared:
            paths = {k: v for k, v in app.routing_paths.items() if not k.startswith("wec_")}
            app = replace(app, routing_paths=paths)

        blocks = routing.compile_for(app, source_registry, settings, tenancy=tenancy)

        assert ("wec_enabled" in blocks, "wec_store" in blocks) == (declared, declared)
        assert "http_auth" in blocks or "server_auth" in blocks


UNASSIGNED = {"default_org": "unassigned", "orgs": ["unassigned"]}
SOUTH = {"writes": [{"org": "acme-prod", "sources": ["filebeat"]}], "forwards": []}


BOTH = {"default_org": "beta", "orgs": ["beta", "acme-prod"]}


def _sites_writing(*orgs):
    return {"relay": {"writes": [{"org": o, "sources": ["x"]} for o in orgs], "forwards": []}}


@pytest.mark.parametrize(
    ("stored", "forwarder", "expected", "off"),
    [
        pytest.param({"south": BOTH}, False, {"south": BOTH}, {}, id="the-stored-entry"),
        pytest.param(
            {"south": BOTH},
            False,
            {"south": {"default_org": "acme-prod", "orgs": ["acme-prod"]}},
            {"beta": "disabled"},
            id="a-disabled-org",
        ),
        pytest.param(
            {"south": {"default_org": "beta", "orgs": ["beta"]}},
            False,
            {"south": UNASSIGNED},
            {"beta": "deleted"},
            id="the-last-org-deleted",
        ),
        pytest.param(
            {"south": _sites_writing("acme-prod", "beta")},
            False,
            {"south": _sites_writing("acme-prod")},
            {"beta": "disabled"},
            id="a-disabled-org-a-site-writes",
        ),
        pytest.param(
            {"south": _sites_writing("beta")},
            False,
            {"south": UNASSIGNED},
            {"beta": "deleted"},
            id="a-deleted-org-a-site-writes",
        ),
        pytest.param({}, False, {"south": UNASSIGNED}, {}, id="none-stored"),
        pytest.param({"south": "by hand"}, False, {"south": UNASSIGNED}, {}, id="not-a-mapping"),
        pytest.param({"south": {"orgs": 7}}, False, {"south": UNASSIGNED}, {}, id="no-org-list"),
        pytest.param(
            {"south": {"relay": SOUTH}},
            True,
            {
                "north": {"relay": {"writes": [], "forwards": ["south"]}},
                "south": {"relay": SOUTH},
            },
            {},
            id="a-site-forwarding-to-it",
        ),
        pytest.param(
            {"south": {"relay": {"writes": [], "forwards": ["gone"]}}},
            True,
            {"south": UNASSIGNED},
            {},
            id="a-stored-site-with-nothing-left",
        ),
        pytest.param({}, True, {"south": UNASSIGNED}, {}, id="a-forward-to-no-site"),
    ],
)
def test_an_unreadable_credential_holds_what_the_overlay_binds_it_to(
    overlay, source_registry, settings, stored, forwarder, expected, off
):
    north = IngestCredential.model_validate(
        {
            "name": "north",
            "org": "acme",
            "listeners": ["http"],
            "relay": {"writes": [], "forwards": ["south"]},
        }
    )
    orgs = tuple(
        org.model_copy(update={"enabled": off.get(org.name) != "disabled"})
        for org in TENANCY.orgs
        if off.get(org.name) != "deleted"
    )
    tenancy = replace(
        TENANCY,
        orgs=orgs,
        credentials=(north,) if forwarder else (),
        unreadable_credentials=frozenset({"south"}),
    )
    path = "config.ingest_bindings.credentials"
    set_path(overlay, path, stored)
    app = catalogue.descriptor(RECEIVER)

    routing.sync(app, overlay, source_registry, settings, tenancy=tenancy)

    assert get_path(overlay, path) == expected
    assert not routing.status(app, overlay, source_registry, settings, tenancy=tenancy).drift


def _receiver(registry, settings, tenancy=NO_TENANCY):
    return routing.compile_for(catalogue.descriptor(RECEIVER), registry, settings, tenancy=tenancy)


class TestReceiverGolden:
    """Every block the receiver compiles, whole, for a deployment with orgs and credentials."""

    def test_the_golden_receiver_blocks(self, fetched_registry, settings):
        assert _receiver(fetched_registry, settings, TENANCY) == {
            "routing": {
                "default_source": "main",
                "default_org_id": "unassigned",
                "topic_suffix": "_land",
                "source_to_topic": {},
                "source_org_id": "disallow",
            },
            "rules": {
                "targets": ["_source", "_org_id"],
                # By name while the deployment's order names no block.
                "rules": [
                    {
                        "id": "source.filebeat",
                        "match": {"field": "_json.app", "op": "equals", "value": "filebeat"},
                        "set": {"_source": {"value": "filebeat"}},
                    },
                    {
                        "id": "source.okta-audit",
                        "match": {"field": "_source", "op": "equals", "value": "okta-audit"},
                        "set": {"_source": {"value": "okta-audit"}},
                    },
                ],
            },
            "ingest_bindings": {
                "credentials": {
                    "acme-agents": {
                        "orgs": ["acme-prod", "acme-dev", "beta"],
                        "default_org": "acme-prod",
                    },
                    "beta-hec": {"orgs": ["beta"], "default_org": "beta"},
                }
            },
            "destinations": {"default": "kafka", "sources": {}},
            "server_auth": {
                "mode": "bearer",
                "bearer": {
                    "secret_source": "file:/var/run/secrets/dfe/ingest-bearer-tokens/http",
                    "refresh_interval_secs": 60,
                },
            },
            "grpc_auth": {"mode": "none"},
            "otlp_auth": {
                "mode": "bearer",
                "bearer": {
                    "secret_source": "file:/var/run/secrets/dfe/ingest-bearer-tokens/otlp",
                    "refresh_interval_secs": 60,
                },
            },
            "splunk_hec_auth": {
                "mode": "bearer",
                "bearer": {
                    "secret_source": "file:/var/run/secrets/dfe/ingest-bearer-tokens/splunk_hec",
                    "refresh_interval_secs": 60,
                },
            },
            "prometheus_rw_auth": {"mode": "none"},
        }

    def test_a_fresh_deployment_binds_no_credential(self, source_registry, settings):
        assert _receiver(source_registry, settings)["ingest_bindings"] == {"credentials": {}}

    def test_the_deployment_setting_reaches_source_org_id(self, source_registry, settings):
        allowing = settings.model_copy(
            update={"ingest": settings.ingest.model_copy(update={"source_org_id": "allow"})}
        )
        assert _receiver(source_registry, allowing)["routing"]["source_org_id"] == "allow"

    def test_a_credential_naming_an_org_that_is_gone_is_left_unbound(
        self, source_registry, settings
    ):
        # Unbound, its records may land in the default org alone: never in the org
        # whose tenant id another org might take next.
        orphaned = Tenancy(
            orgs=TENANCY.orgs[:2],
            credentials=TENANCY.credentials,
        )
        assert _receiver(source_registry, settings, orphaned)["ingest_bindings"] == {
            "credentials": {}
        }

    def test_every_compiled_block_is_one_the_receiver_s_schema_takes(
        self, fetched_registry, settings
    ):
        doc = instances.initial_overlay(instances.instance_of(RECEIVER, "default"))
        routing.apply(
            catalogue.descriptor(RECEIVER), doc, _receiver(fetched_registry, settings, TENANCY)
        )
        accepted = _accepted(RECEIVER, doc["config"])
        assert (
            accepted["ingest_bindings"]["credentials"]["acme-agents"]["default_org"] == "acme-prod"
        )
        assert accepted["server"]["auth"]["mode"] == "bearer"


class TestReceiverOnTheBus:
    def test_a_matched_source_gets_a_row_and_no_destination(self, source_registry, settings):
        compiled = _receiver(source_registry, settings)

        assert compiled["rules"]["rules"] == [
            {
                "id": "source.filebeat",
                "match": {"field": "_json.app", "op": "equals", "value": "filebeat"},
                "set": {"_source": {"value": "filebeat"}},
            }
        ]
        # The bus holds the record between stages, so nothing is addressed.
        assert compiled["destinations"] == {"default": "kafka", "sources": {}}

    def test_a_fetcher_source_is_recognised_by_the_label_its_fetcher_stamps(
        self, fetched_registry, settings
    ):
        compiled = _receiver(fetched_registry, settings)
        by_id = {r["id"]: r for r in compiled["rules"]["rules"]}

        assert by_id["source.okta-audit"] == {
            "id": "source.okta-audit",
            "match": {"field": "_source", "op": "equals", "value": "okta-audit"},
            "set": {"_source": {"value": "okta-audit"}},
        }


class TestReceiverOnDirect:
    def test_every_matched_source_is_addressed(self, direct_settings):
        registry = FakeRegistry([_matched("auth"), _matched("syslog")])

        compiled = _receiver(registry, direct_settings)

        assert compiled["destinations"] == {
            "default": "loader",
            "sources": {"auth": "loader", "syslog": "loader"},
        }

    @pytest.mark.parametrize(
        "needs_an_app",
        [
            pytest.param(lambda: _matched("auth", transform={"engine": "vrl"}), id="transform"),
            pytest.param(lambda: _fetched("auth"), id="fetcher"),
        ],
    )
    def test_a_source_needing_its_own_app_is_left_out_with_a_warning(
        self, direct_settings, monkeypatch, needs_an_app
    ):
        from dfe_engine.services import source_routing

        warnings: list[str] = []
        monkeypatch.setattr(
            source_routing.logger, "warning", lambda message, **fields: warnings.append(message)
        )

        compiled = _receiver(FakeRegistry([needs_an_app(), _matched("syslog")]), direct_settings)

        assert compiled["destinations"]["sources"] == {"syslog": "loader"}
        assert [w for w in warnings if "'auth'" in w and "per-source app" in w]

    def test_an_exists_match_gets_a_destination_of_its_own(self, direct_settings):
        # Destinations key on the label the row set, so a match that tests no
        # value is addressed like any other rather than taking the default.
        present = _matched("auth")
        present.versions["1.0.0"].match.operator = "exists"
        present.versions["1.0.0"].match.value = ""

        compiled = _receiver(FakeRegistry([present]), direct_settings)

        assert compiled["destinations"]["sources"] == {"auth": "loader"}

    def test_the_loader_destination_is_named_but_never_addressed(self, direct_settings):
        """#436: an endpoint here wins over the address the loader is deployed on.

        The receiver synthesises its built-in ``loader`` destination from
        ``loader.grpc_endpoint``, and only while the destination set has not
        declared one (``src/config/mod.rs`` ``resolved_destinations``). Rendering
        an endpoint here short-circuits that, which sent every record on the
        no-bus tier to a port the loader does not listen on.
        """
        registry = FakeRegistry([_matched("auth"), _matched("syslog")])

        compiled = _receiver(registry, direct_settings)

        assert "loader" not in compiled["destinations"]
        assert compiled["destinations"]["default"] == "loader"
        assert list(compiled["destinations"]["sources"].values()) == ["loader", "loader"]

    def test_the_destination_keys_on_the_label_the_row_sets(self, direct_settings):
        registry = FakeRegistry([_matched("auth")])

        compiled = _receiver(registry, direct_settings)

        row = compiled["rules"]["rules"][0]
        assert list(compiled["destinations"]["sources"]) == [row["set"]["_source"]["value"]]

    def test_the_default_flow_compiles_to_the_default_destination(self, direct_settings):
        # `always` matches everything, so it takes the destination an unmatched
        # record already goes to rather than a rule that would shadow the rest.
        default_flow = _matched("default")
        default_flow.versions["1.0.0"].match.operator = "always"
        registry = FakeRegistry([default_flow])

        compiled = _receiver(registry, direct_settings)

        assert compiled["destinations"]["default"] == "loader"
        assert compiled["destinations"]["sources"] == {}
        assert "rules" not in compiled["rules"]


class TestArchivedOnDirect:
    """Nothing holds the record, so the rule that sends it must name both stages."""

    def test_an_archived_source_reaches_the_archiver_beside_the_loader(self, direct_settings):
        registry = FakeRegistry([_matched("auth", archive=True)])

        compiled = _receiver(registry, direct_settings)

        assert compiled["destinations"] == {
            "default": "loader",
            "dfe-archiver": {"grpc": {"endpoint": ARCHIVER_ENDPOINT, "confirms_delivery": False}},
            "sources": {"auth": ["loader", ARCHIVER]},
        }

    def test_with_a_direct_ca_the_archiver_leg_is_tls_and_trusts_it(self):
        # The receiver turns TLS on from the https scheme, and a tls section beside
        # an http endpoint fails its sink build, so both move together.
        tls_settings = deployment(
            default="direct", bus_present=False, direct_tls_ca="/etc/dfe/tls/ca.crt"
        )
        registry = FakeRegistry([_matched("auth", archive=True)])

        destinations = _receiver(registry, tls_settings)["destinations"]

        assert destinations[ARCHIVER]["grpc"] == {
            "endpoint": "https://dfe-archiver:6000",
            "confirms_delivery": False,
            "tls": {"ca_paths": ["/etc/dfe/tls/ca.crt"]},
        }

    @pytest.mark.parametrize("spool", [False, True])
    def test_the_archiver_leg_confirms_delivery_only_with_its_spool_on(self, spool):
        # Without its disk spool the archiver answers a push once the record is
        # queued, so the receiver must not report that leg at least once. The loader confirms.
        spool_settings = deployment(default="direct", bus_present=False, archiver_spool=spool)
        registry = FakeRegistry([_matched("auth", archive=True), _matched("syslog")])

        destinations = _receiver(registry, spool_settings)["destinations"]

        assert destinations[ARCHIVER]["grpc"]["confirms_delivery"] is spool
        assert "loader" not in destinations

    def test_a_source_that_asked_for_none_names_one_destination(self, direct_settings):
        registry = FakeRegistry([_matched("auth")])

        compiled = _receiver(registry, direct_settings)

        assert compiled["destinations"]["sources"]["auth"] == "loader"
        assert ARCHIVER not in compiled["destinations"]

    def test_the_default_flow_fans_out_through_the_default(self, direct_settings):
        # `always` compiles to the default rather than a rule, so an archived main
        # flow has to reach the archiver there or not at all.
        main = _matched("main", archive=True)
        main.versions["1.0.0"].match.operator = "always"
        registry = FakeRegistry([main])

        compiled = _receiver(registry, direct_settings)

        assert compiled["destinations"]["default"] == ["loader", ARCHIVER]
        assert compiled["destinations"][ARCHIVER] == {
            "grpc": {"endpoint": ARCHIVER_ENDPOINT, "confirms_delivery": False}
        }


class TestAStoredRouteWithAnotherOperator:
    """A route stored before the save path refused it must not compile as ``equals``."""

    @pytest.mark.parametrize("operator", ["starts_with", "not_equals", "includes"])
    def test_the_fetcher_compile_refuses_it_naming_the_source_and_operator(
        self, settings, operator
    ):
        from dfe_engine.source.registry import SourceValidationError

        route = {
            "match": {"field": "event.kind", "operator": operator, "value": "alert"},
            "source": "okta-alerts",
        }
        registry = FakeRegistry([_fetched(fetcher={"routes": [route]}), _matched("okta-alerts")])

        with pytest.raises(SourceValidationError, match=rf"'okta-audit'.*'{operator}'"):
            routing.compile_for(
                catalogue.descriptor(FETCHER), registry, settings, instance="okta-audit"
            )

    def test_an_equals_route_still_compiles(self, settings):
        route = {
            "match": {"field": "event.kind", "operator": "equals", "value": "alert"},
            "source": "okta-alerts",
        }
        registry = FakeRegistry([_fetched(fetcher={"routes": [route]}), _matched("okta-alerts")])

        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER), registry, settings, instance="okta-audit"
        )

        assert compiled["output"]["routes"][0]["match_value"] == "alert"


class TestArchiverStack:
    def test_it_reads_the_landing_topic_of_every_source_that_asked(self, settings):
        registry = FakeRegistry([_matched("auth", archive=True), _matched("filebeat")])

        compiled = routing.compile_for(catalogue.descriptor(ARCHIVER), registry, settings)

        assert compiled == {"topics": ["auth_land"]}

    def test_a_deployment_where_nobody_asked_archives_nothing(self, settings):
        # An empty list rather than no block: the archiver's own idle_when reads
        # this path, so the deployment says "no work" instead of falling back to
        # whatever pattern it started with.
        compiled = routing.compile_for(
            catalogue.descriptor(ARCHIVER), FakeRegistry([_matched("filebeat")]), settings
        )

        assert compiled == {"topics": []}

    def test_a_disabled_source_is_not_archived(self, settings):
        registry = FakeRegistry([_matched("auth", archive=True, state="disabled")])

        assert routing.compile_for(catalogue.descriptor(ARCHIVER), registry, settings) == {
            "topics": []
        }

    def test_on_direct_it_reads_no_topic_at_all(self, direct_settings):
        # There is no landing topic to read: the receiver is handed the archiver
        # as a second destination instead.
        registry = FakeRegistry([_matched("auth", archive=True)])

        assert routing.compile_for(catalogue.descriptor(ARCHIVER), registry, direct_settings) == {
            "topics": []
        }

    def test_the_topic_list_lands_where_the_archiver_reads_it(self, settings):
        doc = instances.initial_overlay(instances.instance_of(ARCHIVER, "default"))
        registry = FakeRegistry([_matched("auth", archive=True)])

        routing.sync(catalogue.descriptor(ARCHIVER), doc, registry, settings)

        assert doc["config"]["kafka"]["topics"] == ["auth_land"]

    def test_a_hand_edited_topic_list_is_drift(self, settings):
        # A pattern or an extra topic typed in by hand archives what no source
        # asked for, which is the drift this block exists to remove.
        doc = instances.initial_overlay(instances.instance_of(ARCHIVER, "default"))
        registry = FakeRegistry([_matched("auth", archive=True)])
        app = catalogue.descriptor(ARCHIVER)
        routing.sync(app, doc, registry, settings)

        doc["config"]["kafka"]["topics"] = ["auth_land", "filebeat_land"]

        assert routing.status(app, doc, registry, settings).drift is True
        assert routing.sync(app, doc, registry, settings) is True
        assert doc["config"]["kafka"]["topics"] == ["auth_land"]


class TestReceiverStack:
    def test_the_block_carries_only_the_keys_the_engine_derives(self, source_registry, settings):
        """#401: the deployment's own dead-letter settings must survive a sync.

        ``ReceiverRoutingConfig.dlq`` is a model default the compile never sets,
        and the block is written whole, so emitting it stamps the deployment's own
        values back to the default every time.
        """
        compiled = _receiver(source_registry, settings)

        assert set(compiled["routing"]) == {
            "default_source",
            "default_org_id",
            "topic_suffix",
            "source_to_topic",
            "source_org_id",
        }


class TestLoaderStack:
    def test_the_block_carries_only_the_keys_the_engine_derives(self, source_registry, settings):
        """A model default here would land on a key the deployment set itself.

        The block is written whole, and the loader's own struct defaults every
        field, so a key nobody derived belongs to the deployment - its
        dead-letter switch, its topic suffixes - and must not appear here.
        """
        compiled = routing.compile_for(catalogue.descriptor(LOADER), source_registry, settings)

        assert compiled == {
            "routing": {
                "default_db": settings.clickhouse.effective_data_database,
                "default_org_id": "unassigned",
                "source_to_table": {"filebeat": "filebeat"},
                "table_schema_versions": {},
            }
        }

    def test_the_loader_needs_no_tenancy_to_compile(self, source_registry, settings):
        # With no tenancy a record naming no org is held unassigned, so a caller holding no orgs still compiles it.
        compiled = routing.compile_for(catalogue.descriptor(LOADER), source_registry, settings)
        assert compiled["routing"]["default_org_id"] == "unassigned"


class TestTheDefaultTenantIsYourOrg:
    """Every first hop and the loader stamp a record naming no org with one tenant id."""

    @pytest.mark.parametrize(
        ("home", "expected"),
        [("acme", "acme-prod"), (None, "unassigned"), ("ghost", "unassigned")],
        ids=["your-org", "none-named", "named-org-not-registered"],
    )
    def test_receiver_loader_and_fetcher_agree(self, fetched_registry, settings, home, expected):
        tenancy = replace(TENANCY, home=home)

        def compiled(app: str, **kwargs: Any) -> dict[str, Any]:
            return routing.compile_for(
                catalogue.descriptor(app), fetched_registry, settings, tenancy=tenancy, **kwargs
            )

        fetcher = compiled(FETCHER, instance="okta-audit")
        assert {
            "receiver": compiled(RECEIVER)["routing"]["default_org_id"],
            "loader": compiled(LOADER)["routing"]["default_org_id"],
            "fetcher": fetcher["default_org_id"],
            # A fetched source naming no org is your org's too.
            "fetched-source": fetcher["org_id"],
        } == dict.fromkeys(("receiver", "loader", "fetcher", "fetched-source"), expected)

    @pytest.mark.parametrize(
        ("home", "selected"), [("acme", True), (None, False)], ids=["your-org", "none-named"]
    )
    def test_a_hunt_for_your_org_selects_a_record_naming_no_org(
        self, source_registry, settings, tmp_path, home, selected
    ):
        """The receiver's compiled default, a hunt saved for your org, and the hunt's own read."""
        tenancy = replace(TENANCY, home=home)
        stamped = _receiver(source_registry, settings, tenancy)["routing"]["default_org_id"]
        rules = RuleRegistry(rules_directory=tmp_path, writable=True, refresh_interval=0)
        try:
            rules.save(Rule(rule_id="any", name="any", where_clause="1 = 1"))
        finally:
            rules.close()
        hunt = {
            "rules": [{"rule_name": "any"}],
            "global_source_table_name": "dfe.main",
            "global_target_table_name": "dfe.detection",
            "customers": ["acme"],
            # As the engine stores them when it saves the hunt.
            "customer_tenant_ids": tenant_ids_by_org(["acme"], tenancy.orgs),
        }

        (statement,) = compile_hunt_queries(hunt, "your_org_hunt", rules_dir=tmp_path)
        held = tenant_condition(hunt_tenant_ids(hunt)[0])
        assert held in statement.sql

        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE main (_org_id TEXT)")
            db.execute("INSERT INTO main VALUES (?)", (stamped,))
            rows = db.execute(f"SELECT _org_id FROM main WHERE {held}").fetchall()
        assert rows == ([(stamped,)] if selected else [])


class TestLoaderCapture:
    """Stage 3: a derived schema's capture switches reach the loader's config."""

    @staticmethod
    def _deployment(tmp_path, *, capture_json: bool, capture_raw: bool):
        from dfe_engine.schema.derived import DerivedSchema
        from dfe_engine.schema.derived_registry import DerivedSchemaRegistry, derived_reference
        from dfe_engine.settings import DFESettings

        settings = DFESettings(
            env="dev", transport={"default": "bus"}, schemas={"schemas_dir": str(tmp_path)}
        )
        store = DerivedSchemaRegistry.from_settings(settings)
        store.save(
            DerivedSchema.model_validate(
                {
                    "base": "meta/beats/filebeat",
                    "base_version": "1.0.0",
                    "current": "1.0.0",
                    "path": derived_reference("beats/filebeat_auth"),
                    "versions": {
                        "1.0.0": {
                            "date": "2026-09-21",
                            "summary": "system.auth subset",
                            "capture_json": capture_json,
                            "capture_raw": capture_raw,
                            "select": [{"name": "timestamp"}],
                        }
                    },
                }
            )
        )
        registry = FakeRegistry(
            [
                _matched(
                    "filebeat",
                    schema_config={"derived_schema": "derived/beats/filebeat_auth"},
                )
            ]
        )
        return settings, registry

    def test_turning_the_catch_all_off_reaches_the_loader(self, tmp_path):
        settings, registry = self._deployment(tmp_path, capture_json=False, capture_raw=False)

        compiled = routing.compile_for(catalogue.descriptor(LOADER), registry, settings)

        db = settings.clickhouse.effective_data_database
        assert compiled["capture"] == {f"{db}.filebeat": "extracted_only"}

    def test_dropping_json_alone_leaves_raw_populated(self, tmp_path):
        settings, registry = self._deployment(tmp_path, capture_json=False, capture_raw=True)

        compiled = routing.compile_for(catalogue.descriptor(LOADER), registry, settings)

        db = settings.clickhouse.effective_data_database
        assert compiled["capture"] == {f"{db}.filebeat": "raw_only"}

    def test_keeping_json_alone_compiles_to_json_only(self, tmp_path):
        settings, registry = self._deployment(tmp_path, capture_json=True, capture_raw=False)
        app = catalogue.descriptor(LOADER)
        doc = instances.initial_overlay(instances.instance_of(LOADER, "default"))

        assert routing.sync(app, doc, registry, settings) is True

        db = settings.clickhouse.effective_data_database
        config = _accepted(LOADER, doc["config"])
        assert config["metadata"]["table_capture_modes"] == {f"{db}.filebeat": "json_only"}

    def test_the_safety_net_left_on_writes_nothing(self, tmp_path):
        settings, registry = self._deployment(tmp_path, capture_json=True, capture_raw=True)

        compiled = routing.compile_for(catalogue.descriptor(LOADER), registry, settings)

        assert "capture" not in compiled

    def test_the_compiled_value_lands_where_the_loader_reads_it(self, tmp_path):
        # The engine authors both ends of this connection, so assert that what it
        # writes into the overlay is a config the loader's schema takes, on the
        # key the loader's router builds (<db>.<table>).
        settings, registry = self._deployment(tmp_path, capture_json=False, capture_raw=False)
        app = catalogue.descriptor(LOADER)
        doc = instances.initial_overlay(instances.instance_of(LOADER, "default"))

        assert routing.sync(app, doc, registry, settings) is True

        db = settings.clickhouse.effective_data_database
        config = _accepted(LOADER, doc["config"])
        assert config["metadata"]["table_capture_modes"] == {f"{db}.filebeat": "extracted_only"}

    def test_a_manifest_with_no_capture_path_says_so_rather_than_failing(
        self, tmp_path, monkeypatch
    ):
        # dfe-infra's manifest is the SSoT and a deployment may mount an older
        # copy of it. The compile reflects what that copy declares.
        warnings: list[str] = []
        monkeypatch.setattr(routing.logger, "warning", warnings.append)
        settings, registry = self._deployment(tmp_path, capture_json=False, capture_raw=False)
        app = replace(catalogue.descriptor(LOADER), routing_paths={"routing": "config.routing"})

        compiled = routing.compile_for(app, registry, settings)

        assert "capture" not in compiled
        assert "keep populating _json and _raw" in warnings[0]

    def test_a_derived_schema_only_the_release_ships_still_reaches_the_loader(self, tmp_path):
        # Gitops on puts the store in the deploy repo, which holds no copy of the
        # derived schemas a release ships. The switches resolve where the build does.
        from dfe_engine.settings import DFESettings
        from dfe_engine.yaml_utils import yaml_dump

        schemas = tmp_path / "schemas"
        shipped = schemas / "derived" / "beats" / "filebeat_auth.yaml"
        shipped.parent.mkdir(parents=True)
        yaml_dump(
            {
                "base": "meta/beats/filebeat",
                "base_version": "1.0.0",
                "current": "1.0.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-09-21",
                        "capture_json": False,
                        "capture_raw": False,
                        "select": [{"name": "timestamp"}],
                    }
                },
            },
            shipped,
        )
        settings = DFESettings(
            env="dev",
            transport={"default": "bus"},
            schemas={"schemas_dir": str(schemas)},
            gitops={"enabled": True, "local_path": str(tmp_path / "deploy")},
        )
        registry = FakeRegistry(
            [_matched("filebeat", schema_config={"derived_schema": "derived/beats/filebeat_auth"})]
        )

        compiled = routing.compile_for(catalogue.descriptor(LOADER), registry, settings)

        db = settings.clickhouse.effective_data_database
        assert compiled["capture"] == {f"{db}.filebeat": "extracted_only"}

    def test_turning_it_back_on_clears_the_overlay_entry(self, tmp_path):
        app = catalogue.descriptor(LOADER)
        doc = instances.initial_overlay(instances.instance_of(LOADER, "default"))
        off_settings, off_registry = self._deployment(
            tmp_path / "off", capture_json=False, capture_raw=False
        )
        routing.sync(app, doc, off_registry, off_settings)

        on_settings, on_registry = self._deployment(
            tmp_path / "on", capture_json=True, capture_raw=True
        )
        assert routing.sync(app, doc, on_registry, on_settings) is True
        assert "table_capture_modes" not in doc["config"].get("metadata", {})


class TestFetcherInstance:
    def test_on_the_bus_it_lands_on_its_own_topic(self, fetched_registry, settings):
        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER), fetched_registry, settings, instance="okta-audit"
        )

        assert compiled == {
            "sources": {
                "okta": {
                    "enabled": True,
                    "topic": "okta-audit",
                    "tenant_url": "https://example.okta.com",
                }
            },
            "output": {"type": "kafka"},
            "org_id": "unassigned",
            "default_org_id": "unassigned",
        }

    def test_a_rest_source_nests_its_stanza_under_its_name(self, settings):
        """The fetcher reads sources.rest as instances, each with its own enabled and topic."""
        registry = FakeRegistry(
            [
                _fetched(
                    "runzero-assets",
                    fetcher={"source_type": "rest", "config": {"profile": "runzero"}},
                )
            ]
        )

        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER), registry, settings, instance="runzero-assets"
        )

        assert compiled["sources"] == {
            "rest": {
                "runzero-assets": {
                    "enabled": True,
                    "topic": "runzero-assets",
                    "topic_per_dump_unit": False,
                    "profile": "runzero",
                }
            }
        }

    @pytest.mark.parametrize("family", ["db", "file"])
    def test_the_other_keyed_families_nest_the_same_way(self, settings, family):
        registry = FakeRegistry(
            [_fetched("exports", fetcher={"source_type": family, "config": {}})]
        )

        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER), registry, settings, instance="exports"
        )

        assert compiled["sources"] == {
            family: {"exports": {"enabled": True, "topic": "exports", "topic_per_dump_unit": False}}
        }

    @pytest.mark.parametrize("family", FLAT_FETCHER_FAMILIES)
    def test_every_flat_family_composes_onto_the_family_itself(self, settings, family):
        registry = FakeRegistry([_fetched("vendor", fetcher={"source_type": family, "config": {}})])

        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER), registry, settings, instance="vendor"
        )

        assert compiled["sources"] == {family: {"enabled": True, "topic": "vendor"}}

    def test_a_keyed_source_spanning_two_types_is_still_refused(self, settings):
        """The alignment reads the flat stanza, so the extra level hides no connection."""
        registry = FakeRegistry(
            [
                _fetched(
                    "runzero-assets",
                    fetcher={
                        "source_type": "rest",
                        "config": {"connections": [{"id": "falcon", "type": "crowdstrike"}]},
                    },
                )
            ]
        )

        with pytest.raises(MixedConnectorTypesError, match="crowdstrike, rest"):
            routing.compile_for(
                catalogue.descriptor(FETCHER), registry, settings, instance="runzero-assets"
            )

    def test_sync_writes_a_keyed_stanza_under_the_same_id_as_instance_id(self, settings):
        registry = FakeRegistry(
            [_fetched("runzero-assets", fetcher={"source_type": "rest", "config": {}})]
        )
        app = instances.instance_of(FETCHER, "runzero-assets")
        doc = instances.initial_overlay(app)

        assert routing.sync(app.descriptor, doc, registry, settings, instance="runzero-assets")
        assert set(doc["config"]["sources"]["rest"]) == {doc["config"]["instance_id"]}

    def test_on_direct_it_is_not_run(self, direct_settings):
        with pytest.raises(routing.RoutingNotApplicableError, match="per-source app"):
            routing.compile_for(
                catalogue.descriptor(FETCHER),
                FakeRegistry([_fetched()]),
                direct_settings,
                instance="okta-audit",
            )

    def test_two_connector_types_in_one_fetcher_are_refused(self, settings):
        """The composer is the second gate: a stored source that spans two is not deployed."""
        registry = FakeRegistry(
            [
                _fetched(
                    fetcher={
                        "config": {
                            "connections": [
                                {"id": "tenant-a"},
                                {"id": "falcon", "type": "crowdstrike"},
                            ]
                        }
                    }
                )
            ]
        )

        with pytest.raises(MixedConnectorTypesError, match="crowdstrike, okta") as refusal:
            routing.compile_for(
                catalogue.descriptor(FETCHER), registry, settings, instance="okta-audit"
            )
        assert "'okta-audit'" in str(refusal.value)

    def test_one_type_across_several_connections_compiles(self, settings):
        """Many accounts, one type, one stanza - the shape the suite supports."""
        connections = [{"id": "tenant-a"}, {"id": "tenant-b"}, {"id": "tenant-c"}]
        registry = FakeRegistry([_fetched(fetcher={"config": {"connections": connections}})])

        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER), registry, settings, instance="okta-audit"
        )

        assert compiled["sources"] == {
            "okta": {"enabled": True, "topic": "okta-audit", "connections": connections}
        }

    def test_the_override_dial_compiles_a_mixed_fetcher_with_a_warning(self, monkeypatch):
        from dfe_engine.settings import DFESettings
        from dfe_engine.source import alignment

        warnings: list[dict] = []
        monkeypatch.setattr(
            alignment.logger, "warning", lambda message, **fields: warnings.append(fields)
        )
        registry = FakeRegistry(
            [
                _fetched(
                    fetcher={"config": {"connections": [{"id": "falcon", "type": "crowdstrike"}]}}
                )
            ]
        )

        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER),
            registry,
            DFESettings(env="dev", source={"allow_mixed_fetcher_types": True}),
            instance="okta-audit",
        )

        assert set(compiled["sources"]) == {"okta"}
        assert warnings == [
            {
                "source": "okta-audit",
                "types": ["crowdstrike", "okta"],
                "setting": alignment.MIXED_TYPES_SETTING,
            }
        ]

    def test_a_route_sends_matched_records_to_another_sources_landing(self, settings):
        registry = FakeRegistry(
            [
                _fetched(
                    fetcher={
                        "routes": [
                            {
                                "match": {"field": "event.kind", "value": "alert"},
                                "source": "okta-alerts",
                            }
                        ]
                    }
                ),
                _matched("okta-alerts"),
            ]
        )

        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER), registry, settings, instance="okta-audit"
        )

        assert compiled["output"]["destinations"] == {
            "okta-alerts": {"kafka": {"topic": "okta-alerts"}}
        }
        assert compiled["output"]["routes"] == [
            {"match_field": "event.kind", "match_value": "alert", "destination": "okta-alerts"}
        ]

    @pytest.mark.parametrize(
        ("target", "reason"),
        [(None, "not defined"), ("dormant", "dormant")],
    )
    def test_a_route_to_a_source_that_cannot_take_records_is_refused(
        self, settings, target, reason
    ):
        sources = [
            _fetched(
                fetcher={
                    "routes": [
                        {"match": {"field": "event.kind", "value": "alert"}, "source": "gone"}
                    ]
                }
            )
        ]
        if target is not None:
            sources.append(_matched("gone", state=target))

        with pytest.raises(routing.RoutingNotApplicableError, match=reason):
            routing.compile_for(
                catalogue.descriptor(FETCHER),
                FakeRegistry(sources),
                settings,
                instance="okta-audit",
            )

    def test_a_receiver_source_has_no_fetcher_block(self, fetched_registry, settings):
        with pytest.raises(routing.RoutingNotApplicableError, match="receiver-based"):
            routing.compile_for(
                catalogue.descriptor(FETCHER), fetched_registry, settings, instance="filebeat"
            )

    def test_an_unknown_source_has_no_fetcher_block(self, fetched_registry, settings):
        with pytest.raises(routing.RoutingNotApplicableError, match="no source"):
            routing.compile_for(
                catalogue.descriptor(FETCHER), fetched_registry, settings, instance="nonesuch"
            )

    def test_a_stack_scoped_app_ignores_the_instance(self, fetched_registry, settings):
        app = catalogue.descriptor(RECEIVER)
        assert routing.compile_for(
            app, fetched_registry, settings, instance="okta-audit", tenancy=NO_TENANCY
        ) == routing.compile_for(app, fetched_registry, settings, tenancy=NO_TENANCY)

    def test_sync_writes_the_stanza_into_the_instance_overlay(self, fetched_registry, settings):
        app = instances.instance_of(FETCHER, "okta-audit")
        doc = instances.initial_overlay(app)
        assert routing.sync(app.descriptor, doc, fetched_registry, settings, instance="okta-audit")
        assert doc["config"]["sources"]["okta"]["topic"] == "okta-audit"
        assert doc["config"]["instance_id"] == "okta-audit"
        assert (doc["config"]["org_id"], doc["config"]["default_org_id"]) == (
            "unassigned",
            "unassigned",
        )


class TestFetcherOrg:
    """A fetched source's org is stamped by its fetcher, as that org's first tenant id."""

    def _bound(self, org: str):
        return FakeRegistry([_fetched(fetcher={"org": org})])

    def test_a_bound_source_stamps_its_org_s_first_tenant_id(self, settings):
        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER),
            self._bound("acme"),
            settings,
            instance="okta-audit",
            tenancy=TENANCY,
        )

        assert (compiled["org_id"], compiled["default_org_id"]) == ("acme-prod", "unassigned")

    def test_an_org_with_no_tenant_ids_stamps_its_name(self, settings):
        compiled = routing.compile_for(
            catalogue.descriptor(FETCHER),
            self._bound("beta"),
            settings,
            instance="okta-audit",
            tenancy=TENANCY,
        )

        assert compiled["org_id"] == "beta"

    def test_a_source_bound_to_an_org_that_is_gone_is_not_fetched(self, settings):
        # Running it would stamp a tenant no org holds, which the next org to take
        # that tenant id would read.
        with pytest.raises(routing.RoutingNotApplicableError, match="not registered"):
            routing.compile_for(
                catalogue.descriptor(FETCHER),
                self._bound("gone"),
                settings,
                instance="okta-audit",
                tenancy=TENANCY,
            )

    def test_a_bound_source_compiled_with_no_tenancy_fails_rather_than_stamping_default(
        self, settings
    ):
        with pytest.raises(routing.TenancyNotGivenError):
            routing.compile_for(
                catalogue.descriptor(FETCHER), self._bound("acme"), settings, instance="okta-audit"
            )

    def test_moving_a_source_to_another_org_is_drift(self, settings):
        app = instances.instance_of(FETCHER, "okta-audit")
        doc = instances.initial_overlay(app)
        routing.sync(
            app.descriptor,
            doc,
            self._bound("acme"),
            settings,
            instance="okta-audit",
            tenancy=TENANCY,
        )

        moved = routing.status(
            app.descriptor,
            doc,
            self._bound("beta"),
            settings,
            instance="okta-audit",
            tenancy=TENANCY,
        )

        assert moved.drift is True
        assert moved.compiled["org_id"] == "beta"


class TestTransformInstance:
    def test_on_the_bus_it_reads_land_and_writes_load(self, settings):
        registry = FakeRegistry([_matched("auth", transform={"engine": "vrl"})])

        compiled = routing.compile_for(
            catalogue.descriptor(VRL), registry, settings, instance="auth"
        )

        assert compiled == {
            "source": {"topics": ["auth_land"], "group_id": "dfe-transform-vrl-auth"},
            "sink": {"topic": "auth_load"},
        }

    @pytest.mark.parametrize("engine", ["vrl", "vector", "elastic"])
    def test_on_direct_it_is_not_run(self, direct_settings, engine):
        registry = FakeRegistry([_matched("auth", transform={"engine": engine})])

        with pytest.raises(routing.RoutingNotApplicableError, match="per-source app"):
            routing.compile_for(
                catalogue.descriptor(catalogue.transform_service(engine)),
                registry,
                direct_settings,
                instance="auth",
            )

    def test_the_variant_lands_where_the_app_names_it(self, settings):
        elastic = catalogue.descriptor("dfe-transform-elastic")
        registry = FakeRegistry(
            [_matched("auth", transform={"engine": "elastic", "variant": "okta_system"})]
        )

        compiled = routing.compile_for(elastic, registry, settings, instance="auth")

        assert compiled["source"]["name"] == "okta_system"

    @pytest.mark.parametrize(
        ("id_", "transform", "expected_source"),
        [
            (
                "agent_default_writes_no_mode",
                {"engine": "elastic", "variant": "filebeat.cisco_asa.default"},
                {
                    "topics": ["syslog_land"],
                    "group_id": "dfe-transform-elastic-syslog",
                    "name": "filebeat.cisco_asa.default",
                },
            ),
            (
                "agentless_names_no_program",
                {"engine": "elastic", "mode": "agentless"},
                {
                    "topics": ["syslog_land"],
                    "group_id": "dfe-transform-elastic-syslog",
                    "mode": "agentless",
                },
            ),
            (
                "agentless_detect_with_defaults_is_an_empty_block",
                {"engine": "elastic", "mode": "agentless", "detect": {}},
                {
                    "topics": ["syslog_land"],
                    "group_id": "dfe-transform-elastic-syslog",
                    "mode": "agentless",
                    "detect": {},
                },
            ),
            (
                "agentless_fallback_and_candidates",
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
                    "topics": ["syslog_land"],
                    "group_id": "dfe-transform-elastic-syslog",
                    "mode": "agentless",
                    "detect": {
                        "unmatched": "fallback",
                        "fallback": "filebeat.cisco_asa.default",
                        "candidates": ["filebeat.cisco_asa.default", "filebeat.cisco_ftd.default"],
                    },
                },
            ),
        ],
    )
    def test_the_mode_and_detect_land_where_the_app_names_them(
        self, settings, id_, transform, expected_source
    ):
        elastic = catalogue.descriptor("dfe-transform-elastic")
        registry = FakeRegistry([_matched("syslog", transform=transform)])

        compiled = routing.compile_for(elastic, registry, settings, instance="syslog")

        assert compiled["source"] == expected_source, id_

    def test_an_agentless_instance_is_keyed_by_its_source_and_not_by_a_program(self, settings):
        # The variant is empty, so the instance identity cannot come from it.
        registry = FakeRegistry(
            [_matched("syslog", transform={"engine": "elastic", "mode": "agentless"})]
        )
        app = instances.instance_of("dfe-transform-elastic", "syslog")
        doc = instances.initial_overlay(app)

        routing.sync(app.descriptor, doc, registry, settings, instance="syslog")

        assert app.overlay_name == "dfe-transform-elastic-syslog-values"
        assert "name" not in doc["config"]["source"]
        assert doc["config"]["source"]["mode"] == "agentless"
        found = routing.status(app.descriptor, doc, registry, settings, instance="syslog")
        assert not found.drift

    def test_a_hand_edit_of_the_mode_is_drift_the_sync_reverts(self, settings):
        registry = FakeRegistry(
            [_matched("syslog", transform={"engine": "elastic", "mode": "agentless"})]
        )
        app = instances.instance_of("dfe-transform-elastic", "syslog")
        doc = instances.initial_overlay(app)
        routing.sync(app.descriptor, doc, registry, settings, instance="syslog")
        doc["config"]["source"]["mode"] = "agent"

        assert routing.status(app.descriptor, doc, registry, settings, instance="syslog").drift
        assert routing.sync(app.descriptor, doc, registry, settings, instance="syslog")
        assert doc["config"]["source"]["mode"] == "agentless"

    def test_a_source_with_no_transform_has_no_instance(self, settings):
        with pytest.raises(routing.RoutingNotApplicableError, match="no transform"):
            routing.compile_for(
                catalogue.descriptor(VRL),
                FakeRegistry([_matched("auth")]),
                settings,
                instance="auth",
            )

    def test_a_source_transformed_by_another_app_has_no_instance_here(self, settings):
        registry = FakeRegistry([_matched("auth", transform={"engine": "vector"})])

        with pytest.raises(routing.RoutingNotApplicableError, match="dfe-transform-vector"):
            routing.compile_for(catalogue.descriptor(VRL), registry, settings, instance="auth")


@pytest.mark.parametrize(
    "stored",
    [["auth"], {"source": "auth"}, "auth", 3, [{"source": ["auth"]}]],
    ids=["names", "mapping", "text", "number", "list-for-a-name"],
)
def test_an_external_topics_value_of_another_form_counts_as_none(stored):
    doc = {"config": {"routing": {"external_topics": stored}}}
    compiled = {"routing": {"external_topics": [{"source": "auth", "org_id": ""}]}}

    found = routing.compare(catalogue.descriptor(LOADER), doc, compiled)

    assert found.compiled == {"routing": {}}


def _windows(name: str, host: str) -> IngestCredential:
    row = {"ca_files": ["/ca.pem"], "names": [host]}
    return IngestCredential.model_validate(
        {"name": name, "org": "beta", "orgs": ["beta"], "default_org": "beta", "wec": row}
    )


@pytest.mark.parametrize("readable", [(), ("w",)], ids=["the-only-one", "beside-another"])
def test_an_unreadable_credential_keeps_its_windows_listener(source_registry, settings, readable):
    settings.ingest.wec = WecSettings(cert_file="/c.pem", key_file="/k.pem")
    credentials = [_windows(name, f"{name}.acme.example") for name in ("w", "x")]
    held = replace(TENANCY, credentials=(*TENANCY.credentials, *credentials))
    broken = replace(
        TENANCY,
        credentials=(*TENANCY.credentials, *(c for c in credentials if c.name in readable)),
        unreadable_credentials=frozenset({"w", "x"} - set(readable)),
    )
    app = catalogue.descriptor(RECEIVER)
    doc = instances.initial_overlay(instances.instance_of(RECEIVER, "default"))
    routing.sync(app, doc, source_registry, settings, tenancy=held)
    before = copy.deepcopy(get_path(doc, "config.wec"))
    assert [row["credential"] for row in before["listeners"][0]["identities"]] == ["w", "x"]

    routing.sync(app, doc, source_registry, settings, tenancy=broken)

    assert get_path(doc, "config.wec") == before

    disabled = tuple(org.model_copy(update={"enabled": org.name != "beta"}) for org in broken.orgs)
    unread = replace(broken, orgs=disabled, credentials=TENANCY.credentials)
    routing.sync(app, doc, source_registry, settings, tenancy=unread)

    assert not get_path(doc, "config.wec.listeners", default=None)


@pytest.mark.parametrize(
    "stored",
    [{"writes": [None]}, {"forwards": 3}],
    ids=["a-write-that-is-no-mapping", "forwards-a-number"],
)
def test_a_stored_binding_of_the_wrong_shape_is_not_kept(source_registry, settings, stored):
    tenancy = replace(TENANCY, unreadable_credentials=frozenset({"south", "west"}))
    app = catalogue.descriptor(RECEIVER)
    doc = instances.initial_overlay(instances.instance_of(RECEIVER, "default"))
    west = {"orgs": ["beta"], "default_org": "beta"}
    bound = {"south": {"relay": stored}, "west": west}
    set_path(doc, "config.ingest_bindings.credentials", bound)

    routing.sync(app, doc, source_registry, settings, tenancy=tenancy)

    assert "relay" not in get_path(doc, "config.ingest_bindings.credentials.south")
    assert get_path(doc, "config.ingest_bindings.credentials.west") == west


def test_a_stored_topic_with_no_org_is_not_kept(settings, monkeypatch):
    external = Source.model_validate(
        {
            "source": "theirs",
            "state": "active",
            "deployed_version": "1.0.0",
            "external": {"org": "acme"},
        }
    )
    app = catalogue.descriptor(LOADER)
    doc = instances.initial_overlay(instances.instance_of(LOADER, "default"))
    set_path(doc, "config.routing.external_topics", [{"source": "theirs"}])
    tenancy = Tenancy(unreadable=frozenset({"acme"}))
    logged: list[str] = []
    monkeypatch.setattr(
        "dfe_engine.services.source_routing.logger.warning", lambda text, **_: logged.append(text)
    )

    found = routing.status(app, doc, FakeRegistry([external]), settings, tenancy=tenancy)
    routing.apply(app, doc, found.compiled)

    assert get_path(doc, "config.routing.external_topics") is None
    assert any("'theirs'" in line and "orgs/acme.yaml" in line for line in logged)
