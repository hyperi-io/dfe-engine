#  Project:      dfe-engine
#  File:         tests/unit/test_appmgmt/test_derived.py
#  Purpose:      Tests for keeping the deploy repo's derived app state in step
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Planning the deploy-repo writes the source definitions imply."""

from collections import Counter
from collections.abc import Collection
from typing import Any

import pytest

from dfe_engine.appmgmt import contract, derived, instances
from dfe_engine.gitcrud.engine import ConcurrencyConflictError, get_path, set_path
from dfe_engine.ingest.models import CompatSetting, IngestRules, RuleOrder
from dfe_engine.ingest.store import IngestStore
from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.orgs.models import Org
from dfe_engine.orgs.tenancy import Tenancy
from dfe_engine.source.models import (
    CompatBinding,
    Source,
    SourceWriteRequest,
    source_from_write,
)
from dfe_engine.source.reader import SourceSnapshot
from dfe_engine.source.registry import SourceNotFoundError
from dfe_engine.yaml_utils import yaml_dump_string
from tests.support.present import present

from .conftest import FakeRegistry as _Registry

RECEIVER = "dfe-receiver"
LOADER = "dfe-loader"
FETCHER = "dfe-fetcher"
VRL = "dfe-transform-vrl"
ACTOR = "test"

# A fresh deployment's: no org but the default and no ingest credential.
NO_TENANCY = Tenancy()


def _plan(crud, registry, settings) -> list[derived.DerivedChange]:
    return derived.plan(crud, registry, settings, tenancy=NO_TENANCY)


def _reconcile(crud, registry, settings, **kwargs: Any) -> list[str]:
    return derived.reconcile(crud, registry, settings, tenancy=NO_TENANCY, **kwargs)


def _receiver_source(name: str = "filebeat", state: str = "active", **fields) -> Source:
    return Source.model_validate(
        {
            "source": name,
            "state": state,
            "deployed_version": "1.0.0",
            "match": {"field": "_json.app", "operator": "equals", "value": name},
            **fields,
        }
    )


def _fetcher_source(
    name: str = "crates-audit",
    *,
    state: str = "active",
    deployed: bool = True,
    topic: str = "own",
    route_to: str = "",
) -> Source:
    match = {"field": "kind", "operator": "equals", "value": "x"}
    doc = {
        "source": name,
        "state": state,
        "fetcher": {
            "source_type": "crates_io",
            "topic": topic,
            "config": {"crates": ["dfe-fetcher"], "interval_secs": 3600},
            "routes": [{"match": match, "source": route_to}] if route_to else [],
        },
    }
    if deployed:
        doc["deployed_version"] = "1.0.0"
    return Source.model_validate(doc)


def _account_source(name: str, client_id: str) -> Source:
    """One CrowdStrike tenant as its own source, carrying its own connection."""
    return Source.model_validate(
        {
            "source": name,
            "state": "active",
            "deployed_version": "1.0.0",
            "fetcher": {
                "source_type": "crowdstrike",
                "config": {"connections": [{"id": client_id}]},
            },
        }
    )


def _written(change: derived.DerivedChange) -> dict[str, Any]:
    """The overlay a deploy or sync commits, which a removal does not carry."""
    assert change.doc is not None
    return change.doc


def _put(crud, app, doc):
    crud.put(instances.HELMVARS_CLASS, app.overlay_name, doc, ACTOR, message="test: put")


def _apply(crud, changes):
    """Apply a plan the way the API does, so a second plan can be checked."""
    for change in changes:
        if change.action == "remove":
            crud.delete(instances.HELMVARS_CLASS, change.app.overlay_name, ACTOR, message="rm")
        else:
            _put(crud, change.app, change.doc)


class TestReconcile:
    def test_a_fresh_deploy_gets_its_routing_compiled_in(self, crud, direct_settings):
        for service in (RECEIVER, LOADER):
            app = instances.instance_of(service, "default")
            _put(crud, app, instances.initial_overlay(app))

        done = _reconcile(crud, _Registry([]), direct_settings)

        assert set(done) == {
            f"{RECEIVER}/default: sync routing",
            f"{LOADER}/default: sync routing",
        }
        receiver = instances.instance_of(RECEIVER, "default")
        doc = instances.read_overlay(crud, receiver)
        assert get_path(doc, "config.routing.default_source") == "main"
        # The loader is referenced and left unaddressed: the receiver resolves it
        # from its own loader.grpc_endpoint.
        assert get_path(doc, "config.destinations.default") == "loader"
        assert get_path(doc, "config.destinations.loader") is None
        assert instances.history(crud, receiver)[0].actor == derived.ENGINE_ACTOR

    def test_a_reconciled_repo_is_left_alone(self, crud, settings):
        app = instances.instance_of(RECEIVER, "default")
        _put(crud, app, instances.initial_overlay(app))
        registry = _Registry([_receiver_source()])
        _reconcile(crud, registry, settings)

        assert _reconcile(crud, registry, settings) == []


class TestStackRouting:
    def test_a_deployed_receiver_with_no_routing_is_synced(self, crud, settings):
        app = instances.instance_of(RECEIVER, "main")
        _put(crud, app, instances.initial_overlay(app))

        changes = _plan(crud, _Registry([_receiver_source()]), settings)

        assert [(c.app.service, c.action) for c in changes] == [(RECEIVER, "sync")]
        rules = get_path(_written(changes[0]), "config.rules.rules")
        assert [r["set"]["_source"]["value"] for r in rules] == ["filebeat"]

    def test_a_synced_overlay_is_left_alone(self, crud, settings):
        app = instances.instance_of(RECEIVER, "main")
        _put(crud, app, instances.initial_overlay(app))
        registry = _Registry([_receiver_source()])
        _apply(crud, _plan(crud, registry, settings))

        assert _plan(crud, registry, settings) == []

    def test_a_new_source_changes_the_receiver_and_the_loader(self, crud, settings):
        for service in (RECEIVER, LOADER):
            app = instances.instance_of(service, "main")
            _put(crud, app, instances.initial_overlay(app))
        registry = _Registry([_receiver_source()])
        _apply(crud, _plan(crud, registry, settings))

        changes = _plan(crud, _Registry([_receiver_source(), _receiver_source("syslog")]), settings)

        assert {c.app.service for c in changes} == {RECEIVER, LOADER}
        assert all(c.action == "sync" for c in changes)

    def test_a_fetcher_source_adds_its_receiver_rule(self, crud, settings):
        app = instances.instance_of(RECEIVER, "main")
        _put(crud, app, instances.initial_overlay(app))

        changes = _plan(crud, _Registry([_fetcher_source()]), settings)

        receiver = next(c for c in changes if c.app.service == RECEIVER)
        rules = get_path(_written(receiver), "config.rules.rules")
        assert rules == [
            {
                "id": "source.crates-audit",
                "match": {"field": "_source", "op": "equals", "value": "crates-audit"},
                "set": {"_source": {"value": "crates-audit"}},
            }
        ]

    def test_a_credential_bound_since_the_last_sync_changes_the_receiver_alone(
        self, crud, settings
    ):
        for service in (RECEIVER, LOADER):
            app = instances.instance_of(service, "main")
            _put(crud, app, instances.initial_overlay(app))
        registry = _Registry([_receiver_source()])
        _apply(crud, _plan(crud, registry, settings))
        bound = Tenancy(
            orgs=(Org(name="default", org_ids=["default"]), Org(name="acme")),
            credentials=(
                IngestCredential(
                    name="acme-agents",
                    org="acme",
                    orgs=["acme"],
                    default_org="acme",
                    listeners=["http"],
                ),
            ),
        )

        changes = derived.plan(crud, registry, settings, tenancy=bound)

        assert [(c.app.service, c.action) for c in changes] == [(RECEIVER, "sync")]
        assert get_path(_written(changes[0]), "config.ingest_bindings") == {
            "credentials": {"acme-agents": {"orgs": ["acme"], "default_org": "acme"}}
        }


class TestFetcherInstances:
    def test_a_deployed_fetcher_source_gets_an_instance(self, crud, settings):
        changes = _plan(crud, _Registry([_fetcher_source()]), settings)

        assert [(c.app.service, c.app.instance, c.action) for c in changes] == [
            (FETCHER, "crates-audit", "deploy")
        ]
        doc = _written(changes[0])
        assert doc["deploy"] == {"service": FETCHER, "instance": "crates-audit"}
        assert doc["component"] == "fetcher-crates-audit"
        assert get_path(doc, "config.instance_id") == "crates-audit"
        assert get_path(doc, "config.sources") == {
            "crates_io": {
                "enabled": True,
                "topic": "crates-audit",
                "crates": ["dfe-fetcher"],
                "interval_secs": 3600,
            }
        }

    def test_the_main_topic_reaches_the_stanza(self, crud, settings):
        changes = _plan(crud, _Registry([_fetcher_source(topic="main")]), settings)
        assert get_path(_written(changes[0]), "config.sources.crates_io.topic") == "main"

    @pytest.mark.parametrize(
        "source",
        [
            _fetcher_source(deployed=False),
            _fetcher_source(state="dormant"),
            _fetcher_source(state="disabled"),
            _receiver_source(),
        ],
    )
    def test_nothing_is_deployed_for_a_source_that_is_not_live_and_fetched(
        self, crud, settings, source
    ):
        changes = _plan(crud, _Registry([source]), settings)
        assert [c for c in changes if c.app.service == FETCHER] == []

    def test_an_instance_whose_source_went_dormant_is_removed(self, crud, settings):
        registry = _Registry([_fetcher_source()])
        _apply(crud, _plan(crud, registry, settings))

        changes = _plan(crud, _Registry([_fetcher_source(state="dormant")]), settings)

        assert [(c.app.instance, c.action) for c in changes] == [("crates-audit", "remove")]

    def test_an_instance_whose_source_was_deleted_is_removed(self, crud, settings):
        _apply(crud, _plan(crud, _Registry([_fetcher_source()]), settings))

        changes = _plan(crud, _Registry([]), settings)

        assert [(c.app.instance, c.action) for c in changes] == [("crates-audit", "remove")]

    def test_a_changed_stanza_is_synced_not_redeployed(self, crud, settings):
        _apply(crud, _plan(crud, _Registry([_fetcher_source()]), settings))
        changed = _fetcher_source()
        fetcher = changed.versions["1.0.0"].fetcher
        assert fetcher is not None
        fetcher.config["interval_secs"] = 60

        changes = _plan(crud, _Registry([changed]), settings)

        assert [(c.app.instance, c.action) for c in changes] == [("crates-audit", "sync")]
        assert get_path(_written(changes[0]), "config.sources.crates_io.interval_secs") == 60

    def test_a_hand_edit_to_the_stanza_is_drift(self, crud, settings):
        registry = _Registry([_fetcher_source()])
        _apply(crud, _plan(crud, registry, settings))
        app = instances.instance_of(FETCHER, "crates-audit")
        doc = instances.read_overlay(crud, app)
        doc["config"]["sources"]["crates_io"]["topic"] = "elsewhere"
        _put(crud, app, doc)

        changes = _plan(crud, registry, settings)

        assert [c.action for c in changes] == ["sync"]
        assert get_path(_written(changes[0]), "config.sources.crates_io.topic") == "crates-audit"

    def test_two_sources_of_one_type_get_an_instance_each(self, crud, settings):
        """Two accounts on one connector are two sources, so they are two deployments."""
        registry = _Registry(
            [
                _account_source("crowdstrike-eu", "eu-client"),
                _account_source("crowdstrike-us", "us-client"),
            ]
        )

        changes = _plan(crud, registry, settings)

        assert [(c.app.instance, c.action) for c in changes] == [
            ("crowdstrike-eu", "deploy"),
            ("crowdstrike-us", "deploy"),
        ]
        eu, us = (_written(c) for c in changes)
        # Distinct component: dfe-common.fullname takes the object names from it,
        # so two instances sharing one would fight over the same Deployment.
        assert (eu["component"], us["component"]) == (
            "fetcher-crowdstrike-eu",
            "fetcher-crowdstrike-us",
        )
        assert get_path(eu, "config.sources.crowdstrike.connections") == [{"id": "eu-client"}]
        assert get_path(us, "config.sources.crowdstrike.connections") == [{"id": "us-client"}]
        # instance_id keys the cursor store, so the two must not resume each other's.
        assert get_path(eu, "config.instance_id") == "crowdstrike-eu"
        assert get_path(us, "config.instance_id") == "crowdstrike-us"

    def test_in_step_means_no_changes(self, crud, settings):
        registry = _Registry([_fetcher_source(), _receiver_source()])
        _apply(crud, _plan(crud, registry, settings))
        assert _plan(crud, registry, settings) == []

    def test_a_main_landing_source_gets_its_instance_straight_off_the_create(self, crud, settings):
        write = SourceWriteRequest.model_validate(
            {
                "source": "crates-main",
                "fetcher": {
                    "source_type": "crates_io",
                    "topic": "main",
                    "config": {"crates": ["dfe-fetcher"]},
                },
            }
        )
        source = source_from_write(write, source_name="crates-main")

        changes = _plan(crud, _Registry([source]), settings)

        assert [(c.app.service, c.app.instance, c.action) for c in changes] == [
            (FETCHER, "crates-main", "deploy")
        ]


class TestTransformInstances:
    """A transform instance is derived exactly like a fetcher instance."""

    def test_a_source_that_names_a_transform_gets_its_instance(self, crud, settings):
        source = _receiver_source(transform={"engine": "vrl"})

        changes = _plan(crud, _Registry([source]), settings)

        transform = next(c for c in changes if c.app.service == VRL)
        assert (transform.app.instance, transform.action) == ("filebeat", "deploy")
        assert get_path(_written(transform), "config.source.topics") == ["filebeat_land"]
        assert get_path(_written(transform), "config.sink.topic") == "filebeat_load"

    def test_only_the_app_that_runs_it_gets_an_instance(self, crud, settings):
        source = _receiver_source(transform={"engine": "vrl"})

        changes = _plan(crud, _Registry([source]), settings)

        assert [c.app.service for c in changes if c.app.service.startswith("dfe-transform-")] == [
            VRL
        ]

    def test_a_source_with_no_transform_deploys_none(self, crud, settings):
        changes = _plan(crud, _Registry([_receiver_source()]), settings)

        assert [c for c in changes if c.app.service == VRL] == []

    def test_an_instance_whose_source_dropped_its_transform_is_removed(self, crud, settings):
        _apply(
            crud,
            _plan(crud, _Registry([_receiver_source(transform={"engine": "vrl"})]), settings),
        )

        changes = _plan(crud, _Registry([_receiver_source()]), settings)

        assert [(c.app.service, c.action) for c in changes] == [(VRL, "remove")]


class TestTheStartupReconcileParksAuthoredFiles:
    """The engine's own reconcile keeps and restores a program as the API's does."""

    PROGRAM = {"name": "010_probe.vrl", "content": ".a = 1\n"}

    def _deploy_with_a_program(self, crud, settings):
        source = _receiver_source(transform={"engine": "vrl"})
        _reconcile(crud, _Registry([source]), settings)
        app = instances.instance_of(VRL, "filebeat")
        doc = instances.read_overlay(crud, app)
        doc["fileSets"] = {"transforms": {"files": [dict(self.PROGRAM)]}}
        _put(crud, app, doc)
        return app

    def test_a_dormant_source_parks_its_program(self, crud, settings):
        app = self._deploy_with_a_program(crud, settings)
        dormant = _receiver_source(state="dormant", transform={"engine": "vrl"})

        done = _reconcile(crud, _Registry([dormant]), settings)

        assert done == [f"{VRL}/filebeat: undeploy instance"]
        parked = crud.get(instances.HELMVARS_CLASS, app.parked_name)
        assert parked == {"fileSets": {"transforms": {"files": [self.PROGRAM]}}}

    def test_the_next_deploy_restores_it_and_drops_the_copy(self, crud, settings):
        app = self._deploy_with_a_program(crud, settings)
        dormant = _receiver_source(state="dormant", transform={"engine": "vrl"})
        _reconcile(crud, _Registry([dormant]), settings)

        _reconcile(crud, _Registry([_receiver_source(transform={"engine": "vrl"})]), settings)

        restored = instances.read_overlay(crud, app)
        assert get_path(restored, "fileSets.transforms.files") == [self.PROGRAM]
        assert app.parked_name not in crud.list(instances.HELMVARS_CLASS)

    def test_a_parked_copy_whose_source_is_gone_is_forgotten(self, crud, settings):
        app = self._deploy_with_a_program(crud, settings)
        dormant = _receiver_source(state="dormant", transform={"engine": "vrl"})
        _reconcile(crud, _Registry([dormant]), settings)

        done = _reconcile(crud, _Registry([]), settings)

        assert f"{VRL}/filebeat: drop parked files" in done
        assert app.parked_name not in crud.list(instances.HELMVARS_CLASS)

    @pytest.mark.parametrize(
        ("running", "action"), [("the same", "forget"), ("none", "sync"), ("other", None)]
    )
    def test_a_parked_copy_beside_its_app_is_never_lost(self, crud, settings, running, action):
        app = self._deploy_with_a_program(crud, settings)
        kept = {"fileSets": {"transforms": {"files": [self.PROGRAM]}}}
        crud.put(instances.HELMVARS_CLASS, app.parked_name, kept, ACTOR)
        doc = instances.read_overlay(crud, app)
        if running == "none":
            del doc["fileSets"]
        elif running == "other":
            doc["fileSets"]["transforms"]["files"][0]["content"] = ".a = 2\n"
        _put(crud, app, doc)
        registry = _Registry([_receiver_source(transform={"engine": "vrl"})])
        problems: list[str] = []

        planned = derived.plan(crud, registry, settings, tenancy=NO_TENANCY, problems=problems)
        _reconcile(crud, registry, settings)

        assert [change.action for change in planned] == ([action] if action else [])
        assert [app.parked_name in line for line in problems] == ([] if action else [True])
        assert (app.parked_name in crud.list(instances.HELMVARS_CLASS)) is (action is None)
        after = get_path(instances.read_overlay(crud, app), "fileSets.transforms.files")
        assert after == ([self.PROGRAM] if action else doc["fileSets"]["transforms"]["files"])

    def test_a_source_that_cannot_be_read_keeps_its_apps_and_its_program(self, crud, settings):
        receiver = instances.instance_of(RECEIVER, "main")
        _put(crud, receiver, instances.initial_overlay(receiver))
        app = self._deploy_with_a_program(crud, settings)
        before = [instances.read_overlay(crud, one) for one in (app, receiver)]

        class Unreadable(_Registry):
            def stored_names(self) -> list[str]:
                return ["filebeat"]

        problems: list[str] = []
        planned = derived.plan(
            crud, Unreadable([]), settings, tenancy=NO_TENANCY, problems=problems
        )

        assert (planned, problems) == ([], ["source filebeat can't be read"])
        assert _reconcile(crud, Unreadable([]), settings) == []
        assert [instances.read_overlay(crud, one) for one in (app, receiver)] == before
        assert "filebeat" in str(before[1])


class TestTheStartupReconcileYieldsToMain:
    def test_an_overlay_changed_since_the_plan_is_not_written_over(
        self, crud, direct_settings, monkeypatch
    ):
        app = instances.instance_of(RECEIVER, "main")
        _put(crud, app, instances.initial_overlay(app))
        planned = _plan(crud, _Registry([_receiver_source()]), direct_settings)

        def meanwhile(*_args, **_kwargs):
            _put(crud, app, {**instances.initial_overlay(app), "replicaCount": 7})
            return planned

        monkeypatch.setattr(derived, "plan", meanwhile)

        with pytest.raises(ConcurrencyConflictError):
            _reconcile(crud, _Registry([_receiver_source()]), direct_settings)
        assert instances.read_overlay(crud, app)["replicaCount"] == 7


class TestAnUnreadableFile:
    ACME = Tenancy(orgs=(Org(name="acme", org_ids=["acme-prod"]),))
    BROKEN = Tenancy(unreadable=frozenset({"acme"}))
    FETCHED = _fetcher_source()
    present(FETCHED.versions["1.0.0"].fetcher).org = "acme"
    EXTERNAL = Source.model_validate(
        {
            "source": "theirs",
            "state": "active",
            "deployed_version": "1.0.0",
            "external": {"org": "acme"},
        }
    )

    @pytest.mark.parametrize("source", [FETCHED, EXTERNAL], ids=["fetched", "external_topic"])
    def test_what_is_rendered_for_an_unreadable_org_stands(self, crud, settings, source):
        loader = instances.instance_of(LOADER, "main")
        _put(crud, loader, instances.initial_overlay(loader))
        registry = _Registry([source])
        _apply(crud, derived.plan(crud, registry, settings, tenancy=self.ACME))

        assert derived.plan(crud, registry, settings, tenancy=self.BROKEN) == []

    @pytest.mark.parametrize(
        ("named", "why"),
        [
            (True, "source 'crates-audit' belongs to org 'acme', whose file does not load"),
            (False, "its org file does not load"),
        ],
    )
    def test_a_fetched_source_with_an_unreadable_org_is_a_problem_of_the_plan(
        self, crud, settings, named, why
    ):
        problems: list[str] = []

        derived.plan(
            crud,
            _Registry([self.FETCHED]),
            settings,
            tenancy=self.BROKEN,
            problems=problems,
            names_credentials=named,
        )

        assert problems == [f"source {self.FETCHED.source}: {why}"]

    def test_a_topic_never_rendered_is_left_out(self, crud, settings):
        loader = instances.instance_of(LOADER, "main")
        _put(crud, loader, instances.initial_overlay(loader))

        planned = derived.plan(crud, _Registry([self.EXTERNAL]), settings, tenancy=self.BROKEN)
        _apply(crud, planned)

        assert "external_topics" not in str(instances.read_overlay(crud, loader))

    @pytest.mark.parametrize(
        ("named", "told"),
        [
            (True, ["ingest credential a can't be read", "ingest credential b can't be read"]),
            (False, ["an ingest credential file can't be read"]),
        ],
    )
    def test_a_credential_file_is_a_problem_of_the_plan(self, crud, settings, named, told):
        problems: list[str] = []

        derived.plan(
            crud,
            _Registry([]),
            settings,
            tenancy=Tenancy(unreadable_credentials=frozenset({"b", "a"})),
            problems=problems,
            names_credentials=named,
        )

        assert problems == told


class TestAppsFollowTheTables:
    """A source main records deployed is added to no app before its table is made."""

    def test_a_source_with_no_table_waits_and_its_neighbour_does_not(self, crud, settings):
        receiver = instances.instance_of(RECEIVER, "main")
        _put(crud, receiver, instances.initial_overlay(receiver))
        sources = [_receiver_source("made"), _receiver_source("waits"), _fetcher_source()]

        def changes(*tables: str, unknown: bool = False) -> str:
            planned = derived.plan(
                crud,
                _Registry(sources),
                settings,
                tenancy=NO_TENANCY,
                has_table=lambda source: None if unknown else source.source in tables,
            )
            _apply(crud, planned)
            return str(instances.read_overlay(crud, receiver))

        first, fetchers = changes("made"), instances.list_instances(crud, FETCHER)
        second = changes("made", "waits", "crates-audit")
        # ClickHouse being away takes no running source away.
        third = changes(unknown=True)

        assert ("'made'" in first, "'waits'" in first, fetchers) == (True, False, [])
        assert ("'waits'" in second, third) == (True, second)
        assert [app.instance for app in instances.list_instances(crud, FETCHER)] == ["crates-audit"]

    def test_a_fetcher_routes_to_no_source_without_its_table(self, crud, settings):
        fetcher = _fetcher_source("made", route_to="waits")
        tables = {"made"}

        def fetchers() -> list[str]:
            planned = derived.plan(
                crud,
                _Registry([fetcher, _receiver_source("waits")]),
                settings,
                tenancy=NO_TENANCY,
                has_table=lambda source: source.source in tables,
            )
            _apply(crud, planned)
            return [app.instance for app in instances.list_instances(crud, FETCHER)]

        first = fetchers()
        tables.add("waits")

        assert (first, fetchers()) == ([], ["made"])

    def test_an_overlay_that_cannot_be_read_stops_no_other(self, crud, settings):
        receiver, loader = (instances.instance_of(s, "main") for s in (RECEIVER, LOADER))
        for app in (receiver, loader):
            _put(crud, app, instances.initial_overlay(app))
        torn = crud.repo_path / crud.resource_class(instances.HELMVARS_CLASS).directory
        (torn / f"{receiver.overlay_name}.yaml").write_text("- a\n", encoding="utf-8")
        problems: list[str] = []

        planned = derived.plan(
            crud,
            _Registry([_receiver_source()]),
            settings,
            tenancy=NO_TENANCY,
            problems=problems,
        )

        assert [change.app for change in planned] == [loader]
        assert problems == [f"{receiver.overlay_name} can't be read"]


class _CountingRegistry(_Registry):
    """Counts each read by source name, and the whole list as ``all``."""

    def __init__(self, sources: list[Source]) -> None:
        super().__init__(sources)
        self.reads: Counter[str] = Counter()

    def get_source(self, source_name: str) -> Source:
        self.reads[source_name] += 1
        return super().get_source(source_name)

    def get_all_sources(
        self, enabled_only: bool = False, *, states: Collection[str] | None = None
    ) -> list[Source]:
        self.reads["all"] += 1
        return super().get_all_sources(enabled_only, states=states)


class TestAPlanReadsEachSourceOnce:
    """Every compile reads the sources, and a registry read parses the stored YAML."""

    def test_a_plan_over_stack_and_instance_apps_reads_each_once(self, crud, settings):
        for service in (RECEIVER, LOADER):
            app = instances.instance_of(service, "main")
            _put(crud, app, instances.initial_overlay(app))
        _apply(crud, _plan(crud, _Registry([_fetcher_source()]), settings))
        changed = _fetcher_source()
        fetcher = changed.versions["1.0.0"].fetcher
        assert fetcher is not None
        fetcher.config["interval_secs"] = 60
        registry = _CountingRegistry(
            [changed, _account_source("crowdstrike-eu", "eu-client"), _receiver_source()]
        )

        changes = _plan(crud, registry, settings)

        fetched = [(c.app.instance, c.action) for c in changes if c.app.service == FETCHER]
        assert fetched == [("crates-audit", "sync"), ("crowdstrike-eu", "deploy")]
        assert registry.reads == {"all": 1, "crates-audit": 1, "crowdstrike-eu": 1, "filebeat": 1}

    def test_a_caller_cannot_change_the_source_the_next_compile_reads(self):
        snapshot = SourceSnapshot(_Registry([_fetcher_source()]))

        for source in (snapshot.get_source("crates-audit"), snapshot.get_all_sources()[0]):
            fetcher = source.versions["1.0.0"].fetcher
            assert fetcher is not None
            assert fetcher.config["interval_secs"] == 3600
            fetcher.config["interval_secs"] = 1
        with pytest.raises(SourceNotFoundError):
            snapshot.get_source("gone")


class TestDescribe:
    def test_the_report_line_names_the_instance_and_the_action(self):
        change = derived.DerivedChange(instances.instance_of(FETCHER, "x"), "deploy", {})
        assert change.describe() == "dfe-fetcher/x: deploy instance"


class _OneUnreadable(_Registry):
    """A registry storing a ``torn`` source that no longer parses."""

    def stored_names(self) -> list[str]:
        return [*super().stored_names(), "torn"]


LEGACY = "dfe-legacy-2x"


class _StoredRules(_Registry):
    """A registry whose ingest rules are the deploy repo's."""

    def __init__(self, sources: list[Source], crud) -> None:
        super().__init__(sources)
        self._store = IngestStore(crud)

    def ingest_rules(self) -> IngestRules:
        return self._store.read()


@pytest.mark.parametrize(
    ("path", "text", "told"),
    [
        (
            f"config/compat-profiles/{LEGACY}.yaml",
            "id: [unclosed\n",
            f"compatibility profile {LEGACY} can't be read",
        ),
        (
            f"config/compat-profiles/{LEGACY}.yaml",
            "id: other\n",
            f"compatibility profile {LEGACY} can't be read",
        ),
        ("config/compat-profiles/elastic-agent.yaml", "- a\n", None),
        (
            "governance/settings/ingest-order.yaml",
            "_source: [unclosed\n",
            "governance/settings/ingest-order.yaml: line 2 is not valid",
        ),
        (
            "governance/settings/compat.yaml",
            "profiles: 3\n",
            "governance/settings/compat.yaml: the value of profiles is not valid",
        ),
    ],
    ids=["profile-torn", "profile-wrong", "profile-not-bound", "order", "bindings"],
)
def test_the_receiver_keeps_its_rules_while_an_ingest_rule_document_cannot_be_read(
    crud, settings, path, text, told
):
    receiver, loader = (instances.instance_of(service, "main") for service in (RECEIVER, LOADER))
    for app in (receiver, loader):
        _put(crud, app, instances.initial_overlay(app))
    store = IngestStore(crud)
    store.seed_core_profiles()
    store.put_compat(
        CompatSetting(profiles=[CompatBinding(profile=LEGACY)]), ACTOR, base_revision=None
    )
    store.put_order(RuleOrder(source=["source.zulu", "source.alpha"]), ACTOR, base_revision=None)
    named = [_receiver_source("alpha"), _receiver_source("zulu")]
    _reconcile(crud, _StoredRules(named, crud), settings)
    rules = get_path(instances.read_overlay(crud, receiver), "config.rules")
    assert any(rule["id"].startswith(f"compat.{LEGACY}.") for rule in rules["rules"])
    (crud.repo.path / path).write_text(text)
    credential = IngestCredential(
        name="agents", org="acme", orgs=["acme"], default_org="acme", listeners=["http"]
    )
    tenancy = Tenancy(orgs=(Org(name="acme"),), credentials=(credential,))
    registry = _StoredRules([*named, _receiver_source("fresh")], crud)
    problems: list[str] = []

    _apply(crud, derived.plan(crud, registry, settings, tenancy=tenancy, problems=problems))

    assert problems == ([told] if told else [])
    after = instances.read_overlay(crud, receiver)
    assert (get_path(after, "config.rules") == rules) is bool(told)
    assert "agents" in get_path(after, "config.ingest_bindings.credentials")
    tables = get_path(instances.read_overlay(crud, loader), "config.routing.source_to_table")
    assert "fresh" in tables
    assert derived.plan(crud, registry, settings, tenancy=tenancy) == []


class TestWhileASourceCannotBeRead:
    @pytest.mark.parametrize("topics", [None, 5, ["x"]], ids=["null", "number", "names"])
    def test_every_other_source_is_routed_and_no_route_is_dropped(self, crud, settings, topics):
        apps = [instances.instance_of(service, "main") for service in (RECEIVER, LOADER)]
        for app in apps:
            _put(crud, app, instances.initial_overlay(app))
        named = [_receiver_source(name) for name in ("alpha", "torn", "zulu")]
        _reconcile(crud, _Registry(named), settings)
        receiver, loader = apps
        routes = instances.read_overlay(crud, loader)
        set_path(routes, "config.routing.external_topics", topics)
        _put(crud, loader, routes)
        stored = instances.read_overlay(crud, receiver)
        bindings = get_path(stored, "config.ingest_bindings")
        routing_block = dict(get_path(stored, "config.routing"))
        set_path(stored, "config.ingest_bindings", {"stale": True})
        set_path(stored, "config.routing.default_org_id", "former")
        set_path(stored, "config.destinations.default", ["loader", "dfe-archiver"])
        _put(crud, receiver, stored)
        moved = {"field": "_json.app", "operator": "equals", "value": "moved"}
        readable = [
            _receiver_source("alpha"),
            _receiver_source("fresh"),
            _receiver_source("zulu", match=moved),
        ]

        _reconcile(crud, _OneUnreadable(readable), settings)

        after = instances.read_overlay(crud, receiver)
        assert get_path(after, "config.ingest_bindings") == bindings
        assert get_path(after, "config.routing") == routing_block
        assert get_path(after, "config.destinations.default") == ["loader", "dfe-archiver"]
        rules = get_path(after, "config.rules.rules")
        ids = ["source.alpha", "source.torn", "source.fresh", "source.zulu"]
        assert [rule["id"] for rule in rules] == ids
        assert rules[-1]["match"]["value"] == "moved"
        tables = get_path(instances.read_overlay(crud, loader), "config.routing.source_to_table")
        assert {"torn", "fresh"} <= set(tables)

    def test_an_unreadable_parked_copy_is_not_parked_over(self, crud, settings):
        app = instances.instance_of(VRL, "filebeat")
        doc = instances.initial_overlay(app)
        set_path(doc, "fileSets.transforms.files", {"a.vrl": ".a = 1\n"})
        _put(crud, app, doc)
        cls = crud.resource_class(instances.HELMVARS_CLASS)
        crud.repo.publish(
            {f"{cls.directory}/{app.parked_name}{cls.suffix}": "a: {\n"}, "test: damage"
        )
        registry = _Registry([_receiver_source(state="dormant")])

        planned = _plan(crud, registry, settings)

        assert [change for change in planned if change.app == app] == []

    def test_a_parked_copy_restored_only_in_part_is_kept(self, crud, settings):
        app = instances.instance_of(VRL, "filebeat")
        _put(crud, app, instances.initial_overlay(app))
        kept = {"fileSets": {"transforms": {"files": {"a.vrl": ".a = 1\n"}}, "gone": {"x": 1}}}
        crud.put(instances.HELMVARS_CLASS, app.parked_name, kept, ACTOR, message="test: park")
        source = _receiver_source(transform={"engine": "vrl"})
        problems: list[str] = []

        planned = derived.plan(
            crud, _Registry([source]), settings, tenancy=NO_TENANCY, problems=problems
        )

        assert [change.unpark for change in planned if change.app == app] == [False]
        assert problems == [f"{app.parked_name}: not all of it could be restored"]

    @pytest.mark.parametrize(
        "schema",
        ["{", '{"type": "object", "properties": {"routing": {"type": "string"}}}'],
        ids=["unreadable", "refuses-the-overlay"],
    )
    def test_a_contract_costs_only_its_own_app(self, crud, settings, monkeypatch, tmp_path, schema):
        mounted = tmp_path / "contracts" / RECEIVER
        mounted.mkdir(parents=True)
        (mounted / "config-schema.json").write_text(schema, encoding="utf-8")
        monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(mounted.parent))
        apps = [instances.instance_of(service, "main") for service in (RECEIVER, LOADER)]
        for app in apps:
            crud.repo.publish(
                {
                    instances.overlay_file(crud, app): yaml_dump_string(
                        instances.initial_overlay(app)
                    )
                },
                "test: seed",
            )

        done = _reconcile(crud, _Registry([]), settings)

        assert done == [f"{LOADER}/main: sync routing"]
