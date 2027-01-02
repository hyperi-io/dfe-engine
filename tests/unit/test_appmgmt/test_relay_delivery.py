#  Project:      dfe-engine
#  File:         tests/unit/test_appmgmt/test_relay_delivery.py
#  Purpose:      Which overlay writes are refused while a relay credential exists
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the receiver and loader need set while a relay credential exists, on a real deploy repo."""

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from dulwich import porcelain

from dfe_engine.api.pack_apps import PackApps
from dfe_engine.appmgmt import appconfig, contract, derived, instances, routing, seed_instances
from dfe_engine.appmgmt.catalogue import APP_CATALOGUE
from dfe_engine.appmgmt.relay_delivery import (
    LOADER,
    TRANSFORMS,
    RelayDeliveryError,
    require_safe_apps,
    standing_fault,
)
from dfe_engine.gitcrud import ConcurrencyConflictError, GitCrud, default_registry
from dfe_engine.gitcrud.engine import set_path
from dfe_engine.gitcrud.staged import StagedCrud
from dfe_engine.gitops.repo import GitopsRepo, read_scope
from dfe_engine.governance.actions import ActionDef, ActionStore
from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.orgs.models import Org
from dfe_engine.orgs.tenancy import RECEIVER, Tenancy
from dfe_engine.settings import DFESettings
from dfe_engine.source.models import Source
from dfe_engine.source.registry import read_tenancy_from
from dfe_engine.yaml_utils import yaml_dump_string
from tests.support.deploy_remote import remote_files, seeded_remote, write_meanwhile
from tests.support.receiver_contract import mount_loader_with_no_queue, mount_switched_off

from .conftest import FakeRegistry

ACTOR = "test"
DLQ = "routing.dlq"
ACKS = "kafka.librdkafka_overrides"
OFF = {f"config.{DLQ}.enabled": False}
DURABLE = {f"config.{DLQ}.file_durable": True}
SITE = {"writes": [{"org": "acme", "sources": ["dns"]}]}
NORTH = {"config.ingest_bindings.credentials.north": {"relay": SITE}}
HAS_TO_KEEP = "ingest_bindings.credentials has to keep"

WITH_A_SITE = Tenancy(
    orgs=(Org(name="acme", org_ids=["acme"]),),
    credentials=(
        IngestCredential.model_validate(
            {"name": "north", "org": "acme", "listeners": ["http"], "relay": SITE}
        ),
    ),
)


def _forwarding(site: str) -> IngestCredential:
    """north with nothing of its own to write, forwarding *site*."""
    relay = {"writes": [], "forwards": [site]}
    return IngestCredential.model_validate(
        {"name": "north", "org": "acme", "listeners": ["http"], "relay": relay}
    )


@pytest.fixture
def crud(tmp_path) -> GitCrud:
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), repo_url="", branch="main", push=False)
    return GitCrud(repo, default_registry())


@pytest.fixture
def settings() -> Iterator[DFESettings]:
    """A Kubernetes deployment with a bus and a site's credential, judging every write."""
    held = DFESettings(env="dev", transport={"default": "bus"}, deployment={"target": "kubernetes"})
    appconfig.judge_writes_by(lambda: held)
    read_tenancy_from(lambda: WITH_A_SITE)
    yield held
    appconfig.judge_writes_by(None)
    read_tenancy_from(None)


@pytest.fixture
def compose(settings, tmp_path) -> DFESettings:
    """The same on Compose, where the engine renders each app's config over a base."""
    (tmp_path / "base").mkdir()
    settings.deployment.target = "docker"
    settings.deployment.app_config_dir = str(tmp_path / "app-config")
    settings.deployment.app_config_base_dir = str(tmp_path / "base")
    settings.deployment.app_env_dir = str(tmp_path / "app-env")
    return settings


def _base(settings, service: str, text: str) -> Path:
    path = Path(settings.deployment.app_config_base_dir) / f"{service}.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _broken_contract(monkeypatch, root: Path, service: str) -> None:
    """Mount a schema for *service* that does not parse."""
    (root / service).mkdir(parents=True)
    (root / service / contract.SCHEMA_FILE).write_text("{", encoding="utf-8")
    monkeypatch.setenv(contract.CONTRACT_DIR_ENV, str(root))


def _name(service: str) -> str:
    return instances.instance_of(service, "main").overlay_name


def _doc(service: str, values: dict[str, Any] | None = None) -> dict:
    """*service*'s first overlay, with each dot path of *values* set in it."""
    doc = instances.initial_overlay(instances.instance_of(service, "main"))
    for path, value in (values or {}).items():
        set_path(doc, path, value)
    return doc


def _refusal(
    crud: GitCrud, service: str, values: dict[str, Any] | None = None, name: str = ""
) -> str:
    """Why the write of this overlay is refused, empty where it lands."""
    name = name or _name(service)
    try:
        crud.put(instances.HELMVARS_CLASS, name, _doc(service, values), ACTOR)
    except RelayDeliveryError as exc:
        return str(exc)
    return ""


def _before_the_site(crud: GitCrud, service: str, values: dict[str, Any]) -> None:
    """Store an overlay as it was written while no site existed."""
    read_tenancy_from(Tenancy)
    assert _refusal(crud, service, values) == ""
    read_tenancy_from(lambda: WITH_A_SITE)


def _create_refusal(crud: GitCrud, settings: DFESettings) -> str:
    """Why a new relay credential is refused, empty where it is not."""
    try:
        require_safe_apps(crud, settings)
    except RelayDeliveryError as exc:
        return str(exc)
    return ""


@pytest.mark.parametrize(
    ("service", "setting", "refused", "taken"),
    [
        (RECEIVER, "server.acknowledgements.enabled", False, True),
        (RECEIVER, "otlp.acknowledgements.enabled", False, True),
        (RECEIVER, ACKS, {"acks": 1}, {"acks": "all"}),
        (RECEIVER, ACKS, {" request.required.acks ": "0"}, {" request.required.acks ": -1}),
        (RECEIVER, f"{DLQ}.enabled", False, True),
        (RECEIVER, f"{DLQ}.mode", "kafka_only", "file_only"),
        (RECEIVER, f"{DLQ}.mode", "kafka_only", "no_such_mode"),
        (RECEIVER, f"{DLQ}.file_enabled", False, True),
        (RECEIVER, f"{DLQ}.file_durable", False, True),
        (RECEIVER, f"{DLQ}.file_max_bytes", 1232895, 1232896),
        (RECEIVER, f"{DLQ}.file_max_bytes", 0, 32 << 20),
        (LOADER, f"{DLQ}.enabled", False, True),
        (LOADER, f"{DLQ}.mode", "disabled", "kafka_only"),
        (LOADER, "kafka.acknowledgements.enabled", False, True),
        *((name, "source.acknowledgements.enabled", False, True) for name in TRANSFORMS),
    ],
)
class TestEachSetting:
    @pytest.mark.parametrize("root", ["config", "configOverrides"])
    def test_a_write_is_held_to_it(self, crud, settings, root, service, setting, refused, taken):
        assert _refusal(crud, service, {f"{root}.{setting}": taken}) == ""

        refusal = _refusal(crud, service, {f"{root}.{setting}": refused})

        assert service in refusal
        assert setting in refusal

    def test_a_new_site_is_held_to_the_base_config(
        self, crud, compose, service, setting, refused, taken
    ):
        for value, held in ((taken, False), (refused, True)):
            block: dict[str, Any] = {}
            set_path(block, setting, value)
            _base(compose, service, yaml_dump_string(block))
            refusal = _create_refusal(crud, compose)
            assert (service in refusal and setting in refusal) is held, refusal


@pytest.mark.parametrize(
    ("service", "values", "refused"),
    [
        pytest.param(RECEIVER, {"file_max_bytes": 0, "kafka_enabled": False}, "", id="no-kafka"),
        pytest.param(RECEIVER, {"file_max_bytes": 0, "mode": "file_only"}, "", id="file-only"),
        pytest.param(RECEIVER, {"file_max_bytes": -1}, "file_max_bytes", id="below-zero"),
        pytest.param(RECEIVER, {"file_max_bytes": "lots"}, "file_max_bytes", id="no-number"),
        pytest.param(LOADER, {"file_enabled": False}, "", id="loader-kafka-alone"),
        pytest.param(LOADER, {"kafka_enabled": False}, "", id="loader-file-alone"),
        pytest.param(
            LOADER, {"file_enabled": False, "kafka_enabled": False}, DLQ, id="loader-neither"
        ),
        pytest.param(
            LOADER, {"mode": "file_only", "file_enabled": False}, DLQ, id="loader-no-file"
        ),
    ],
)
def test_the_dead_letter_keys_are_read_together(crud, settings, service, values, refused):
    refusal = _refusal(crud, service, {f"config.{DLQ}.{key}": v for key, v in values.items()})

    assert refused in refusal
    assert bool(refusal) == bool(refused)


@pytest.mark.parametrize(
    ("values", "refused"),
    [
        ({"config.transport": "grpc", "config.grpc.acknowledgements.enabled": False}, "grpc"),
        ({"config.transport": "grpc", "config.kafka.acknowledgements.enabled": False}, ""),
        ({"config.grpc.acknowledgements.enabled": False}, ""),
        (
            {
                "config.transport": "grpc",
                "extraEnv.DFE_LOADER_TRANSPORT": "kafka",
                "extraEnv.DFE_LOADER_KAFKA__ACKNOWLEDGEMENTS__ENABLED": "false",
            },
            "DFE_LOADER_KAFKA__ACKNOWLEDGEMENTS__ENABLED",
        ),
    ],
    ids=["grpc-in-use", "kafka-unused", "grpc-unused", "env-picks-the-input"],
)
def test_the_loader_acknowledges_the_input_in_use(crud, settings, values, refused):
    refusal = _refusal(crud, LOADER, values)

    assert refused in refusal
    assert bool(refusal) == bool(refused)


@pytest.mark.parametrize(
    ("service", "values", "with_a_broker"),
    [
        (RECEIVER, {f"config.{ACKS}": {"acks": 1}}, True),
        (RECEIVER, {f"config.{DLQ}.file_max_bytes": 0}, True),
        (LOADER, {f"config.{DLQ}.mode": "kafka_only"}, False),
    ],
    ids=["acks", "whole-records", "loader-kafka-only"],
)
@pytest.mark.parametrize("named", ["", "config", "extraEnv"])
def test_kafka_counts_only_where_there_is_a_broker(
    crud, settings, service, values, with_a_broker, named
):
    settings.transport.bus_present = False
    env = f"extraEnv.{service.upper().replace('-', '_')}_KAFKA_BROKERS"
    brokers = {"": {env: " , "}, "config": {"config.kafka.brokers": ["b:9092"]}}

    refusal = _refusal(crud, service, {**values, **brokers.get(named, {env: "b:9092, "})})

    assert bool(refusal) is (with_a_broker if named else not with_a_broker)


NESTED = [
    (RECEIVER, "SERVER__ACKNOWLEDGEMENTS__ENABLED", "false", "true"),
    (RECEIVER, "OTLP__ACKNOWLEDGEMENTS__ENABLED", "false", "true"),
    (RECEIVER, "OTLP", "{}", ""),
    (RECEIVER, "KAFKA__LIBRDKAFKA_OVERRIDES__ACKS", "1", "-1"),
    (RECEIVER, "ROUTING__DLQ__ENABLED", "no", "true"),
    (RECEIVER, "Routing__Dlq__Mode", '"kafka_only"', "cascade"),
    (RECEIVER, "ROUTING__DLQ__FILE_ENABLED", False, True),
    (RECEIVER, "ROUTING__DLQ__FILE_DURABLE", " false ", " true "),
    (RECEIVER, "ROUTING__DLQ__FILE_MAX_BYTES", 1232895, "1232896"),
    (RECEIVER, "ROUTING__DLQ", "{enabled=true}", None),
    (RECEIVER, "SERVER", "{}", ""),
    (LOADER, "ROUTING__DLQ__ENABLED", "false", "true"),
    (LOADER, "ROUTING__DLQ__MODE", "disabled", "cascade"),
    (LOADER, "ROUTING", "{}", ""),
]
FLAT = [
    (RECEIVER, "DLQ_ENABLED", "No", "yes"),
    (RECEIVER, "DLQ_ENABLED", "0", "off"),
    (RECEIVER, "DLQ_MODE", "kafka_only", ""),
    (LOADER, "DLQ_ENABLED", "FALSE", "1"),
    (LOADER, "DLQ_MODE", "disabled", "Disabled"),
]


@pytest.mark.parametrize(
    ("service", "name", "refused", "taken"),
    [(app, f"_{name}", *values) for app, name, *values in (*NESTED, *FLAT)]
    + [(app, f"__{name}", *values) for app, name, *values in NESTED],
)
def test_an_environment_name_is_judged_as_the_app_reads_it(
    crud, settings, service, name, refused, taken
):
    path = f"extraEnv.{service.upper().replace('-', '_')}{name}"

    assert _refusal(crud, service, {path: taken}) == ""
    assert path in _refusal(crud, service, {path: refused})


@pytest.mark.parametrize(
    ("env", "refused"),
    [
        pytest.param({"_DLQ_MODE": "cascade", "_ROUTING__DLQ__MODE": "kafka_only"}, "", id="flat"),
        pytest.param(
            {"_ROUTING__DLQ__ENABLED": "true", "__ROUTING__DLQ__ENABLED": "false"},
            "differently",
            id="two-nested",
        ),
    ],
)
def test_two_names_for_one_setting(crud, settings, env, refused):
    values = {f"extraEnv.DFE_RECEIVER{name}": value for name, value in env.items()}

    refusal = _refusal(crud, RECEIVER, values)

    assert refused in refusal
    assert bool(refusal) == bool(refused)


class TestOnlyAnAddedFaultIsRefused:
    WRONG = {**OFF, **DURABLE, **NORTH}

    @pytest.mark.parametrize(
        ("values", "refused"),
        [
            pytest.param({**WRONG, "replicaCount": 3}, "", id="left-standing"),
            pytest.param({**OFF, **DURABLE}, HAS_TO_KEEP, id="the-binding-goes"),
            pytest.param({**DURABLE, **NORTH}, "", id="mended"),
            pytest.param({**WRONG, f"config.{DLQ}.mode": "kafka_only"}, "mode", id="one-more"),
        ],
    )
    def test_on_a_doc_already_wrong(self, crud, settings, values, refused):
        _before_the_site(crud, RECEIVER, self.WRONG)

        refusal = _refusal(crud, RECEIVER, values)

        assert refused in refusal
        assert bool(refusal) == bool(refused)
        assert f"{DLQ}.enabled" not in refusal

    @pytest.mark.parametrize(
        ("tenancy", "refused", "named"),
        [
            pytest.param(lambda: WITH_A_SITE, True, "", id="held"),
            pytest.param(lambda: _unreadable_credential(), True, "", id="unreadable"),
            pytest.param(
                lambda: replace(
                    WITH_A_SITE, credentials=(), unreadable_credentials=frozenset({"north"})
                ),
                True,
                "ingest-credentials/north.yaml",
                id="its-file-does-not-load",
            ),
            pytest.param(
                lambda: replace(WITH_A_SITE, unreadable_credentials=frozenset({"beta-torn"})),
                True,
                "",
                id="held-beside-another-s-torn-file",
            ),
            pytest.param(
                lambda: replace(
                    WITH_A_SITE,
                    credentials=(_forwarding("south"),),
                    unreadable_credentials=frozenset({"south"}),
                ),
                True,
                "ingest-credentials/south.yaml",
                id="forwards-to-a-file-that-does-not-load",
            ),
            pytest.param(
                lambda: replace(
                    WITH_A_SITE, credentials=(), unreadable_credentials=frozenset({"beta-torn"})
                ),
                False,
                "",
                id="another-s-file-does-not-load",
            ),
            pytest.param(lambda: replace(WITH_A_SITE, credentials=()), False, "", id="deleted"),
            pytest.param(lambda: WITH_A_SITE.without_org("acme"), False, "", id="org-disabled"),
        ],
    )
    def test_a_binding_stays_while_a_sync_would_write_it(
        self, crud, settings, tenancy, refused, named
    ):
        other = Tenancy(
            orgs=WITH_A_SITE.orgs,
            credentials=(WITH_A_SITE.credentials[0].model_copy(update={"name": "south"}),),
        )
        assert _refusal(crud, RECEIVER, {**DURABLE, **NORTH}) == ""
        read_tenancy_from(lambda: other)
        assert _refusal(crud, RECEIVER, {**DURABLE, **NORTH, "replicaCount": 3}) == ""

        read_tenancy_from(tenancy)

        refusal = _refusal(crud, RECEIVER, DURABLE)
        assert (HAS_TO_KEEP in refusal) is refused
        if named:
            assert f"{named} can't be read" in refusal
        else:
            assert "north" not in refusal
            assert "ingest-credentials/" not in refusal

    def test_a_name_that_cannot_be_judged_stands_at_one_value(self, crud, settings):
        path = "extraEnv.DFE_RECEIVER_ROUTING__DLQ"
        _before_the_site(crud, RECEIVER, {path: "{enabled=true}"})

        assert _refusal(crud, RECEIVER, {path: "{enabled=true}", "replicaCount": 3}) == ""
        assert path in _refusal(crud, RECEIVER, {path: "{enabled=false}"})

    def test_the_first_binding_is_not_added_to_a_doc_already_wrong(self, crud, settings):
        _before_the_site(crud, RECEIVER, OFF)

        assert _refusal(crud, RECEIVER, {**OFF, "replicaCount": 3}) == ""
        assert f"{DLQ}.enabled" in _refusal(crud, RECEIVER, self.WRONG)

    def test_a_bound_receiver_keeps_its_file_durable(self, crud, settings):
        assert _refusal(crud, RECEIVER, {**DURABLE, **NORTH}) == ""

        assert "file_durable" in _refusal(crud, RECEIVER, NORTH)
        assert _refusal(crud, RECEIVER, {**NORTH, "config.wec.enabled": True}) == ""


class TestTheFirstBindingIsHeldToEveryApp:
    """A site goes live in the receiver's config, whatever landed while it was out of it."""

    BOUND = {**DURABLE, **NORTH}

    @pytest.mark.parametrize("target", ["kubernetes", "docker"])
    @pytest.mark.parametrize(
        ("service", "setting"),
        [
            (LOADER, f"{DLQ}.enabled"),
            *((name, "source.acknowledgements.enabled") for name in TRANSFORMS),
        ],
    )
    def test_a_fault_in_another_app_keeps_the_site_out(
        self, crud, compose, target, service, setting
    ):
        compose.deployment.target = target
        _before_the_site(crud, service, {f"config.{setting}": False})
        assert _refusal(crud, RECEIVER, DURABLE) == ""

        refusal = _refusal(crud, RECEIVER, self.BOUND)

        assert service in refusal
        assert setting in refusal
        assert _refusal(crud, service, {f"config.{setting}": True}) == ""
        assert _refusal(crud, RECEIVER, self.BOUND) == ""
        # Only the write that brings a site in is held to them.
        _before_the_site(crud, service, {f"config.{setting}": False})
        assert _refusal(crud, RECEIVER, {**self.BOUND, "replicaCount": 3}) == ""

    @pytest.mark.parametrize("on", [True, False])
    def test_the_other_apps_are_judged_as_the_same_change_leaves_them(self, crud, settings, on):
        _before_the_site(crud, LOADER, {f"config.{DLQ}.enabled": not on})
        items = [
            (instances.HELMVARS_CLASS, _name(RECEIVER), _doc(RECEIVER, self.BOUND)),
            (instances.HELMVARS_CLASS, _name(LOADER), _doc(LOADER, {f"config.{DLQ}.enabled": on})),
        ]

        try:
            crud.put_many(items, ACTOR, "install")
        except RelayDeliveryError as exc:
            assert not on, exc

        assert (_name(RECEIVER) in crud.list(instances.HELMVARS_CLASS)) is on

    def test_an_overlay_that_does_not_load_keeps_it_out(self, crud, settings):
        assert _refusal(crud, LOADER) == ""
        (crud.repo_path / "values" / f"{_name(LOADER)}.yaml").write_text("a: [", encoding="utf-8")

        assert _name(LOADER) in _refusal(crud, RECEIVER, self.BOUND)
        assert _refusal(crud, RECEIVER, DURABLE) == ""


@pytest.mark.parametrize(
    ("tenancy", "told"),
    [(WITH_A_SITE, True), (Tenancy(), False)],
    ids=["a-site", "no-site"],
)
def test_reviews_that_are_safe_alone_are_judged_once_both_have_merged(
    crud, settings, tenancy, told
):
    read_tenancy_from(lambda: WITH_A_SITE)
    apart = [{f"config.{DLQ}.{key}": False} for key in ("file_enabled", "kafka_enabled")]
    for values in apart:
        assert _refusal(crud, LOADER, values) == ""
        assert standing_fault(crud, settings) == ""

    stored = crud.repo_path / "values" / f"{_name(LOADER)}.yaml"
    stored.write_text(yaml_dump_string(_doc(LOADER, apart[0] | apart[1])), encoding="utf-8")
    read_tenancy_from(lambda: tenancy)

    assert (LOADER in standing_fault(crud, settings)) is told


@pytest.mark.parametrize(
    "tenancy",
    [
        pytest.param(Tenancy(), id="no-site"),
        pytest.param(
            Tenancy(credentials=WITH_A_SITE.credentials, relays_read=False), id="no-relay-key"
        ),
        pytest.param(None, id="no-orgs-on-this-host"),
    ],
)
def test_nothing_is_refused_without_a_site_the_receiver_reads(crud, settings, tenancy):
    read_tenancy_from(lambda: tenancy)

    assert _refusal(crud, RECEIVER, OFF) == ""


def test_an_overlay_is_judged_by_the_app_it_deploys(crud, settings):
    doc = _doc(RECEIVER, OFF)
    crud.put(instances.HELMVARS_CLASS, "dfe-receiver-main-parked", doc, ACTOR)
    assert _create_refusal(crud, settings) == ""

    with pytest.raises(RelayDeliveryError):
        crud.put(instances.HELMVARS_CLASS, "by-hand-values", doc, ACTOR)


def test_an_overlay_that_turns_to_another_app_starts_with_no_fault(crud, settings):
    read_tenancy_from(Tenancy)
    crud.put(instances.HELMVARS_CLASS, "by-hand-values", _doc(LOADER, OFF), ACTOR)
    read_tenancy_from(lambda: WITH_A_SITE)

    with pytest.raises(RelayDeliveryError, match=RECEIVER):
        crud.put(instances.HELMVARS_CLASS, "by-hand-values", _doc(RECEIVER, OFF), ACTOR)


def test_an_app_whose_own_default_is_wrong_deploys_only_with_it_mended(
    crud, settings, tmp_path, monkeypatch
):
    mount_loader_with_no_queue(monkeypatch, tmp_path / "contract")

    assert f"{DLQ}.enabled" in _refusal(crud, LOADER)
    assert _refusal(crud, LOADER, {f"config.{DLQ}.enabled": True}) == ""

    crud.delete(instances.HELMVARS_CLASS, _name(LOADER), ACTOR)
    assert crud.list(instances.HELMVARS_CLASS) == []


@pytest.mark.parametrize("listener", ["server", "otlp"])
def test_a_new_site_waits_on_no_setting_its_sync_writes(
    crud, settings, tmp_path, monkeypatch, listener
):
    mount_switched_off(monkeypatch, tmp_path / "contract", RECEIVER, listener, "acknowledgements")
    crud.put(instances.HELMVARS_CLASS, _name(RECEIVER), _doc(RECEIVER), ACTOR)

    assert _create_refusal(crud, settings) == ""


class TestOnCompose:
    BASE_OFF = "routing: {dlq: {enabled: false}}\n"
    ON = {f"config.{DLQ}.enabled": True}

    def test_the_overlay_covers_the_base(self, crud, compose):
        _base(compose, RECEIVER, self.BASE_OFF)
        assert _refusal(crud, RECEIVER, {"replicaCount": 3}) == ""
        assert "enabled" in _create_refusal(crud, compose)

        assert _refusal(crud, RECEIVER, self.ON) == ""

        assert _create_refusal(crud, compose) == ""

    def test_config_overrides_reach_no_app(self, crud, compose):
        assert _refusal(crud, RECEIVER, {f"configOverrides.{DLQ}.enabled": False}) == ""

    @pytest.mark.parametrize("read", [True, False])
    def test_extra_env_counts_where_a_container_reads_it(self, crud, compose, read):
        if not read:
            compose.deployment.app_env_dir = ""

        refusal = _refusal(crud, RECEIVER, {"extraEnv.DFE_RECEIVER_DLQ_ENABLED": "false"})

        assert bool(refusal) is read

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("DFE_RECEIVER_DLQ_MODE", "${DLQ_MODE}"),
            ("DFE_RECEIVER_DLQ_MODE", "file_only #kafka_only"),
            ("DFE_RECEIVER_DLQ_ENABLED", "${DLQ_ENABLED:-false}"),
            ("DFE_RECEIVER_DLQ_ENABLED", "false # off"),
        ],
    )
    def test_a_value_compose_may_rewrite_is_refused(self, crud, compose, name, text):
        refusal = _refusal(crud, RECEIVER, {f"extraEnv.{name}": text})

        assert f"{name} holds" in refusal
        assert _refusal(crud, RECEIVER, {"extraEnv.OTHER": text}) == ""

    def test_a_stack_that_renders_no_config_is_not_judged(self, crud, compose):
        _base(compose, LOADER, self.BASE_OFF)
        compose.deployment.app_config_dir = ""

        assert _refusal(crud, RECEIVER, OFF) == ""
        assert _create_refusal(crud, compose) == ""

    @pytest.mark.parametrize("text", ["routing: [", "- a list\n"], ids=["yaml", "shape"])
    def test_a_base_that_cannot_be_read_stops_a_new_site_and_no_sync(self, crud, compose, text):
        path = _base(compose, RECEIVER, text)

        assert str(path) in _create_refusal(crud, compose)
        assert _refusal(crud, RECEIVER, {**NORTH, **DURABLE}) == ""
        assert "enabled" in _refusal(crud, RECEIVER, {**NORTH, **DURABLE, **OFF})
        assert "file_durable" in _refusal(crud, RECEIVER, NORTH)

    def test_the_app_is_the_one_the_overlay_s_name_says(self, crud, compose):
        other = {**OFF, "deploy.service": "dfe-archiver"}
        assert RECEIVER in _refusal(crud, RECEIVER, other)

        read_tenancy_from(Tenancy)
        assert _refusal(crud, RECEIVER, other) == ""
        read_tenancy_from(lambda: WITH_A_SITE)

        assert RECEIVER in _create_refusal(crud, compose)

    def test_only_the_overlay_that_is_rendered_is_judged(self, crud, compose):
        first, second = _name(RECEIVER), "dfe-receiver-next-values"
        assert _refusal(crud, RECEIVER) == ""

        assert _refusal(crud, RECEIVER, OFF, second) == ""
        assert _create_refusal(crud, compose) == ""

        with pytest.raises(RelayDeliveryError, match="enabled"):
            crud.delete(instances.HELMVARS_CLASS, first, ACTOR)
        assert "enabled" in _refusal(crud, RECEIVER, OFF, "dfe-receiver-a-values")

    @pytest.mark.parametrize("service", TRANSFORMS)
    def test_every_overlay_of_a_transform_is_judged(self, crud, compose, service):
        wrong = {"config.source.acknowledgements.enabled": False}
        second = f"{service}-zeek-values"
        assert _refusal(crud, service) == ""

        assert service in _refusal(crud, service, wrong, second)
        assert _refusal(crud, service, {}, second) == ""
        assert service in _refusal(crud, service, wrong, second)

        read_tenancy_from(Tenancy)
        assert _refusal(crud, service, wrong, second) == ""
        read_tenancy_from(lambda: WITH_A_SITE)
        assert service in standing_fault(crud, compose)
        assert service in _create_refusal(crud, compose)
        assert _refusal(crud, service, {**wrong, "replicaCount": 3}, second) == ""
        crud.delete(instances.HELMVARS_CLASS, _name(service), ACTOR)

    @pytest.mark.parametrize("service", TRANSFORMS)
    def test_the_first_overlay_of_a_transform_is_judged_over_its_base(self, crud, compose, service):
        _base(compose, service, "source:\n  acknowledgements:\n    enabled: false\n")

        assert "source.acknowledgements.enabled" in _refusal(crud, service)
        assert _refusal(crud, service, {"config.source.acknowledgements.enabled": True}) == ""

    def test_a_fault_in_one_transform_stands_for_no_other(self, crud, compose):
        service, wrong = TRANSFORMS[0], {"config.source.acknowledgements.enabled": False}
        _before_the_site(crud, service, wrong)

        assert service in _refusal(crud, service, wrong, f"{service}-zeek-values")

    @pytest.mark.parametrize(
        ("env", "refused"),
        [
            pytest.param({"dfe_receiver_routing__dlq__enabled": "false"}, True, id="any-case"),
            pytest.param({"ZZ": "1\nDFE_RECEIVER_DLQ_ENABLED=false"}, True, id="in-a-value"),
            pytest.param({"DFE_RECEIVER_DLQ_ENABLED=false\nZZ": 1}, True, id="in-a-key"),
            pytest.param({"ZZ": "1\n export DFE_RECEIVER_DLQ_ENABLED=false"}, True, id="export"),
            pytest.param({"DFE_RECEIVER_DLQ_ENABLED": "'false'"}, True, id="quoted"),
            pytest.param(
                {"DFE_RECEIVER_DLQ_ENABLED": "false", "ZZ": "1\nDFE_RECEIVER_DLQ_ENABLED=true"},
                False,
                id="mended-later",
            ),
        ],
    )
    def test_the_last_assignment_of_a_variable_wins(self, crud, compose, env, refused):
        assert bool(_refusal(crud, RECEIVER, {"extraEnv": env})) is refused

    @pytest.mark.parametrize("how", ["delete", "put_many", "plan"])
    def test_a_delete_is_judged_by_the_base_it_leaves(self, crud, compose, how):
        def delete() -> None:
            name = _name(RECEIVER)
            if how == "delete":
                crud.delete(instances.HELMVARS_CLASS, name, ACTOR)
            elif how == "plan":
                StagedCrud(crud).unstage(instances.HELMVARS_CLASS, name)
            else:
                crud.put_many([], ACTOR, "drop", deletions=[(instances.HELMVARS_CLASS, name)])

        _base(compose, RECEIVER, self.BASE_OFF)
        assert _refusal(crud, RECEIVER, self.ON) == ""

        with pytest.raises(RelayDeliveryError, match="enabled"):
            delete()
        assert _name(RECEIVER) in crud.list(instances.HELMVARS_CLASS)

        _base(compose, RECEIVER, "{}\n")
        delete()
        # A plan writes nothing.
        assert (_name(RECEIVER) in crud.list(instances.HELMVARS_CLASS)) is (how == "plan")


def test_a_refused_removal_leaves_the_app_and_goes_on(crud, compose):
    apps = {f"dfe-transform-{engine}": engine for engine in ("vrl", "vector")}

    def reconcile(state: str) -> list[str]:
        sources = [
            Source.model_validate(
                {
                    "source": engine,
                    "state": state,
                    "deployed_version": "1.0.0",
                    "match": {"field": "_json.app", "operator": "equals", "value": engine},
                    "transform": {"engine": engine},
                }
            )
            for engine in apps.values()
        ]
        return derived.reconcile(crud, FakeRegistry(sources), compose, tenancy=WITH_A_SITE)

    reconcile("active")
    kept, gone = (instances.instance_of(service, engine) for service, engine in apps.items())
    doc = instances.read_overlay(crud, kept)
    doc["fileSets"] = {"transforms": {"files": [{"name": "010_a.vrl", "content": ".a = 1\n"}]}}
    crud.put(instances.HELMVARS_CLASS, kept.overlay_name, doc, ACTOR)
    _base(compose, kept.service, "source: {acknowledgements: {enabled: false}}\n")
    set_path(doc, "config.source.acknowledgements.enabled", True)
    crud.put(instances.HELMVARS_CLASS, kept.overlay_name, doc, ACTOR)

    done = reconcile("dormant")

    assert done == [f"{gone.service}/vector: undeploy instance"]
    assert crud.list(instances.HELMVARS_CLASS) == [kept.overlay_name]


def test_a_chart_s_app_goes_with_its_overlay(crud, settings):
    _before_the_site(crud, RECEIVER, OFF)

    crud.delete(instances.HELMVARS_CLASS, _name(RECEIVER), ACTOR)

    assert _create_refusal(crud, settings) == ""


def test_one_refused_overlay_stops_the_whole_change(crud, settings):
    """A pack writes its objects as one change, so none of them lands."""
    items = [
        (instances.HELMVARS_CLASS, _name(RECEIVER), _doc(RECEIVER)),
        (instances.HELMVARS_CLASS, _name(LOADER), _doc(LOADER, OFF)),
    ]

    with pytest.raises(RelayDeliveryError, match=LOADER):
        crud.put_many(items, ACTOR, "install")

    assert crud.list(instances.HELMVARS_CLASS) == []


def test_seeded_defaults_are_judged_at_their_commit(crud, settings, tmp_path, monkeypatch):
    mount_loader_with_no_queue(monkeypatch, tmp_path / "contract")
    settings.deployment.profile = "slim"
    # The preview reads no site, and every later read finds one.
    before = iter([Tenancy()])
    read_tenancy_from(lambda: next(before, WITH_A_SITE))

    with pytest.raises(RelayDeliveryError, match=LOADER):
        seed_instances.seed_default_instances(crud, settings)

    assert crud.list(instances.HELMVARS_CLASS) == []


def _unreadable_credential() -> Tenancy:
    raise ValueError("north.yaml does not load")


@pytest.mark.parametrize(
    ("default", "other", "refused"),
    [
        pytest.param((True, False), (False, True), False, id="moves-the-queue"),
        pytest.param((True, True), (False, False), True, id="drops-both-destinations"),
    ],
)
def test_a_param_is_judged_with_every_change_that_takes_it(crud, settings, default, other, refused):
    crud.put(instances.HELMVARS_CLASS, _name(LOADER), _doc(LOADER), ACTOR)
    changes = [
        {
            "cls": instances.HELMVARS_CLASS,
            "name": _name(LOADER),
            "path": f"config.{DLQ}.{key}",
            "value": {"$param": "queue", "map": {"a": default[i], "b": other[i]}},
        }
        for i, key in enumerate(("file_enabled", "kafka_enabled"))
    ]
    action = ActionDef.model_validate(
        {
            "name": "move-queue",
            "description": "move the dead letter queue",
            "required_action": "action:invoke:move-queue",
            "params": {"queue": {"type": "enum", "values": ["a", "b"], "default": "a"}},
            "changes": changes,
        }
    )

    _, errors = ActionStore(crud).preview(action)

    assert bool(errors) is refused, errors


@pytest.mark.parametrize(
    ("unread", "refused"),
    [("credential", True), ("credential-file", True), ("org", True), ("contract", False)],
)
def test_an_unread_credential_or_org_counts_as_a_site(
    crud, settings, tmp_path, monkeypatch, unread, refused
):
    read_tenancy_from(Tenancy)
    if unread == "credential":
        read_tenancy_from(_unreadable_credential)
    elif unread == "credential-file":
        read_tenancy_from(lambda: Tenancy(unreadable_credentials=frozenset({"north"})))
    elif unread == "org":
        read_tenancy_from(lambda: Tenancy(unreadable=frozenset({"acme"})))
    else:
        _broken_contract(monkeypatch, tmp_path / "contract", LOADER)

    assert _refusal(crud, RECEIVER, {"replicaCount": 3}) == ""
    assert ("enabled" in _refusal(crud, RECEIVER, OFF)) is refused


@pytest.mark.parametrize("unread", [True, False])
def test_a_site_counts_while_the_receiver_s_contract_cannot_be_read(
    crud, settings, tmp_path, monkeypatch, unread
):
    read_tenancy_from(lambda: replace(WITH_A_SITE, relays_read=False))
    if unread:
        _broken_contract(monkeypatch, tmp_path / "contract", RECEIVER)

    assert ("enabled" in _refusal(crud, LOADER, OFF)) is unread


def test_a_contract_that_cannot_be_read_stops_a_new_site(crud, settings, tmp_path, monkeypatch):
    _broken_contract(monkeypatch, tmp_path / "contract", LOADER)

    assert LOADER in _create_refusal(crud, settings)


@pytest.mark.parametrize("name", ["dfe-loader-main-values", "by-hand-values"])
def test_a_new_site_is_refused_while_an_overlay_cannot_be_read(crud, settings, name):
    crud.put(instances.HELMVARS_CLASS, name, {"replicaCount": 1}, ACTOR)
    (crud.repo_path / "values" / f"{name}.yaml").write_text("a: [", encoding="utf-8")

    assert name in _create_refusal(crud, settings)


def test_a_new_site_is_refused_while_the_remote_does_not_answer(tmp_path, settings):
    a, _ = _replicas(tmp_path)
    assert _create_refusal(a, settings) == ""
    (tmp_path / "remote.git").rename(tmp_path / "gone.git")

    assert "remote" in _create_refusal(a, settings)


OVERRIDES = [
    pytest.param("configOverrides.ingest_bindings", "x", id="chart"),
    pytest.param("extraEnv.DFE_RECEIVER_INGEST_BINDINGS__CREDENTIALS__NORTH__ORG", "x", id="env"),
    pytest.param("extraEnv.DFE_RECEIVER__INGEST_BINDINGS__CREDENTIALS", "x", id="two-underscores"),
    pytest.param("extraEnv.dfe_receiver_Ingest_Bindings", "x", id="mixed-case"),
    pytest.param("extraEnv.ZZ", "1\nDFE_RECEIVER_INGEST_BINDINGS__LISTENERS=x", id="second-line"),
    pytest.param("extraEnv.ZZ", "1\nexport\tDFE_RECEIVER_INGEST_BINDINGS__X=x", id="export-tab"),
]


@pytest.mark.parametrize(("path", "value"), OVERRIDES)
def test_a_hand_override_of_the_bindings_is_refused(crud, settings, path, value):
    with pytest.raises(contract.RefusedConfigError, match="ingest credentials"):
        _refusal(crud, RECEIVER, {path: value})

    assert _refusal(crud, LOADER, {path: value}) == ""


@pytest.mark.parametrize(
    ("target", "service"),
    [("kubernetes", ""), ("docker", ""), ("docker", "dfe-archiver")],
)
def test_an_override_is_refused_whatever_app_the_overlay_names(crud, compose, target, service):
    compose.deployment.target = target
    path = "extraEnv.DFE_RECEIVER_INGEST_BINDINGS"

    with pytest.raises(contract.RefusedConfigError, match="ingest credentials"):
        _refusal(crud, RECEIVER, {"deploy.service": service, path: "x"})


def test_an_override_counts_from_when_the_overlay_turns_to_the_receiver(crud, settings):
    override = {"extraEnv.DFE_RECEIVER_INGEST_BINDINGS": "x"}
    assert _refusal(crud, LOADER, override, "by-hand-values") == ""

    with pytest.raises(contract.RefusedConfigError, match="ingest credentials"):
        _refusal(crud, RECEIVER, override, "by-hand-values")


@pytest.mark.parametrize(("path", "value"), OVERRIDES)
def test_a_stored_override_stops_only_a_write_that_changes_it(crud, settings, path, value):
    name = _name(RECEIVER)
    stored = crud.repo_path / "values" / f"{name}.yaml"
    crud.put(instances.HELMVARS_CLASS, name, _doc(RECEIVER), ACTOR)
    stored.write_text(yaml_dump_string(_doc(RECEIVER, {path: value})), encoding="utf-8")
    porcelain.add(str(crud.repo_path), paths=[str(stored)])
    porcelain.commit(
        str(crud.repo_path), message=b"test: override", author=b"a <a@b.c>", sign=False
    )

    assert _refusal(crud, RECEIVER, {path: value, "replicaCount": 3}) == ""
    with pytest.raises(contract.RefusedConfigError, match="ingest credentials"):
        _refusal(crud, RECEIVER, {path: f"{value}y"})

    doc = crud.get(instances.HELMVARS_CLASS, name)
    compiled = {"ingest_bindings": {"credentials": {}}}
    app = APP_CATALOGUE[RECEIVER]
    assert routing.compare(app, doc, compiled).drift
    assert routing.sync_compiled(app, doc, compiled)
    assert contract.binding_overrides(doc, RECEIVER) == {}
    assert crud.put(instances.HELMVARS_CLASS, name, doc, ACTOR).changed


@pytest.mark.parametrize("listener", ["server", "otlp"])
@pytest.mark.parametrize(("value", "compiled"), [(True, True), (False, False)])
def test_a_pack_reads_an_operator_s_acknowledgements_as_an_edit(
    crud, settings, value, compiled, listener
):
    read_tenancy_from(Tenancy)
    path = f"config.{listener}.acknowledgements.enabled"
    assert _refusal(crud, RECEIVER, {path: value}) == ""

    apps = PackApps(None, settings, StagedCrud(crud))  # ty: ignore[invalid-argument-type]

    assert (path in apps.engine_paths(_name(RECEIVER))) is compiled


def _replicas(tmp_path: Path) -> tuple[GitCrud, GitCrud]:
    """Two engines on one deploy remote, each with a clone of its own."""
    remote, branch = seeded_remote(tmp_path)
    engines = []
    for name in ("a", "b"):
        repo = GitopsRepo(
            local_path=str(tmp_path / name), repo_url=remote.as_uri(), branch=branch, push=True
        )
        repo.ensure()
        engines.append(GitCrud(repo, default_registry()))
    return engines[0], engines[1]


@pytest.mark.parametrize("batched", [False, True], ids=["one-write", "batch"])
def test_a_write_made_again_is_judged_again(tmp_path, monkeypatch, settings, batched):
    a, b = _replicas(tmp_path)
    read_tenancy_from(Tenancy)

    def a_site_arrives() -> None:
        read_tenancy_from(lambda: WITH_A_SITE)
        b.put(instances.HELMVARS_CLASS, "other-values", {"replicaCount": 1}, ACTOR)

    write_meanwhile(monkeypatch, a.repo, "_push_commit", a_site_arrives)

    with pytest.raises(RelayDeliveryError, match="enabled"):
        if batched:
            with a.batch("install"):
                assert _refusal(a, RECEIVER, OFF) == ""
        else:
            a.put(instances.HELMVARS_CLASS, _name(RECEIVER), _doc(RECEIVER, OFF), ACTOR)

    assert remote_files(tmp_path / "remote.git", ("values/",)) == {"values/other-values.yaml"}


def test_a_fault_repaired_elsewhere_is_not_put_back(tmp_path, settings):
    a, b = _replicas(tmp_path)
    _before_the_site(a, RECEIVER, OFF)

    with read_scope():
        assert a.list(instances.HELMVARS_CLASS) == [_name(RECEIVER)]
        assert _refusal(b, RECEIVER, {f"config.{DLQ}.enabled": True}) == ""

        assert "enabled" in _refusal(a, RECEIVER, OFF)


def test_judging_a_conditional_write_takes_no_newer_head(tmp_path, monkeypatch, settings):
    a, b = _replicas(tmp_path)
    assert _refusal(a, LOADER) == ""
    write_meanwhile(monkeypatch, a.repo, "_run_admit", lambda: _refusal(b, RECEIVER))

    with pytest.raises(ConcurrencyConflictError):
        a.put(
            instances.HELMVARS_CLASS,
            _name(LOADER),
            _doc(LOADER, {"replicaCount": 3}),
            ACTOR,
            base_revision=a.head_revision(),
        )


def test_a_new_site_is_judged_on_the_remote_s_head(tmp_path, settings):
    a, b = _replicas(tmp_path)

    with read_scope():
        assert _create_refusal(a, settings) == ""
        _before_the_site(b, RECEIVER, OFF)

        assert RECEIVER in _create_refusal(a, settings)


def test_a_write_in_a_batch_is_judged_before_the_commit(crud, settings):
    with pytest.raises(RelayDeliveryError, match="enabled"), crud.batch("install"):
        crud.put(instances.HELMVARS_CLASS, _name(RECEIVER), _doc(RECEIVER, OFF), ACTOR)

    assert crud.list(instances.HELMVARS_CLASS) == []


def test_a_direct_deployment_s_loader_acknowledges_grpc(crud, settings):
    settings.transport.default = "direct"

    refusal = _refusal(crud, LOADER, {"config.grpc.acknowledgements.enabled": False})

    assert "grpc.acknowledgements.enabled" in refusal
