#  Project:      dfe-engine
#  File:         tests/unit/test_schema/test_dead_letter_topics.py
#  Purpose:      Every declared topic exists, or the deployment is not ready
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The engine names the topics it creates, and refuses to run without them.

The names are checked against the dfe-schemas manifest the engine renders at
bootstrap, so a rename on either side fails here rather than on a broker that
discards every dead letter.
"""

import json
from collections.abc import Iterable
from pathlib import Path

import pytest

from dfe_engine.appmgmt import contract
from dfe_engine.kafka.topics import TopicAdmin
from dfe_engine.schema.phase import (
    BootstrapTopicError,
    _bootstrap_specs,
    apply_topics,
)
from dfe_engine.schema.plan import build_plan
from dfe_engine.services.registry import default_configs
from dfe_engine.settings import DFESettings
from dfe_engine.source.models import _topic_policy
from dfe_engine.yaml_utils import deep_merge, yaml_load_string

EMITTED = Path(__file__).parents[2] / "fixtures" / "contract"


def _app_defaults(app: str) -> dict:
    """What ``app`` runs for every key its config leaves out, off its emitted schema."""
    return contract.config_defaults(json.loads((EMITTED / app / contract.SCHEMA_FILE).read_text()))


def _settings(
    *,
    bus: bool = True,
    bootstrap_topics: bool = True,
    size: int | None = None,
    factor: int | None = None,
) -> DFESettings:
    return DFESettings(
        env="dev",
        transport={"default": "bus" if bus else "direct", "bus_present": bus},
        kafka={
            "bootstrap_servers": "broker:9092",
            "bootstrap_topics": bootstrap_topics,
            "topic_max_message_bytes": size,
            "topic_replication_factor": factor,
        },
    )


@pytest.fixture(scope="module")
def plan():
    return build_plan(settings=_settings(), client=None, broker_count=99)


@pytest.fixture(scope="module")
def declared(plan) -> set[str]:
    return {r.topic["name"] for r in plan.topics() if r.topic}


class _Broker(TopicAdmin):
    """A broker's topic list, refusing to create *refuse* until its *relents_after* first tries."""

    def __init__(
        self,
        present: Iterable[str] = (),
        refuse: Iterable[str] = (),
        *,
        nodes: int = 3,
        relents_after: int | None = None,
    ) -> None:
        self.present: set[str] = set(present)
        self.refuse: set[str] = set(refuse)
        self.nodes = nodes
        self.relents_after = relents_after
        self.lists = 0
        self.configs: dict[str, dict[str, str]] = {}
        self.replicas: dict[str, int] = {}

    def node_count(self, *, timeout: float = 10.0) -> int:
        return self.nodes

    def list_topic_names(self, *, timeout: float = 10.0) -> set[str]:
        if self.lists == self.relents_after:
            self.refuse.clear()
        self.lists += 1
        return set(self.present)

    def create(
        self,
        name: str,
        *,
        partitions: int,
        replication_factor: int,
        config: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        if name in self.refuse:
            raise RuntimeError("TOPIC_AUTHORIZATION_FAILED")
        self.present.add(name)
        self.configs[name] = dict(config or {})
        self.replicas[name] = replication_factor


class _Untouchable(TopicAdmin):
    def __init__(self) -> None:
        pass

    def node_count(self, *, timeout: float = 10.0) -> int:
        raise AssertionError("a deployment with no topic set asked the broker")

    def list_topic_names(self, *, timeout: float = 10.0) -> set[str]:
        raise AssertionError("a deployment with no topic set asked the broker")


class TestNames:
    @pytest.mark.parametrize("app", ["dfe-receiver", "dfe-loader"])
    def test_the_app_dead_letters_to_a_topic_the_engine_creates(self, declared, app):
        assert _app_defaults(app)["routing"]["dlq"]["topic"] in declared

    @pytest.mark.parametrize(
        "name",
        [
            "receiver-default.yaml",
            "receiver-production.yaml",
            "loader-default.yaml",
            "loader-production.yaml",
        ],
    )
    def test_every_shipped_config_names_a_created_topic(self, declared, name):
        text = default_configs(DFESettings(env="dev", secrets={"provider": "openbao"}))[name]
        app = "dfe-receiver" if name.startswith("receiver-") else "dfe-loader"
        # Over the app's defaults, so a seed that leaves the topic to the app is judged by it.
        runs = deep_merge(_app_defaults(app), yaml_load_string(text))
        assert runs["routing"]["dlq"]["topic"] in declared


class TestTheGate:
    def test_a_broker_holding_every_topic_creates_nothing(self, plan, declared):
        broker = _Broker(present=declared)

        assert apply_topics(plan, _settings(), wait_seconds=0, admin=broker)[0] == []

    def test_every_missing_topic_is_created(self, plan, declared):
        broker = _Broker()

        created, skipped, _ = apply_topics(plan, _settings(), wait_seconds=0, admin=broker)

        assert (set(created), skipped, broker.present) == (declared, "", declared)
        assert {"main_land", "dfe_loader_dlq"} <= declared

    @pytest.mark.parametrize("name", ["dfe_loader_dlq", "main_land"])
    def test_a_topic_the_broker_refuses_fails_the_pass_by_name(self, plan, name):
        broker = _Broker(refuse={name})

        with pytest.raises(BootstrapTopicError, match=f"{name}: the broker refused it"):
            apply_topics(plan, _settings(), wait_seconds=0, admin=broker)

    @pytest.mark.parametrize(
        ("factor", "reason"),
        [(None, "the broker count could not be read"), (3, "broker unreachable")],
    )
    def test_an_unreachable_broker_fails_the_pass(self, plan, factor, reason):
        # No admin injected: the real admin is built, and the unit suite has no broker.
        with pytest.raises(BootstrapTopicError, match=f"main_land: {reason}"):
            apply_topics(plan, _settings(factor=factor), wait_seconds=0)

    @pytest.mark.parametrize(
        "settings",
        [_settings(bus=False), _settings(bootstrap_topics=False)],
        ids=["no-bus", "topic-bootstrap-off"],
    )
    def test_a_deployment_with_no_topic_set_never_asks_the_broker(self, plan, settings):
        created, skipped, drift = apply_topics(plan, settings, wait_seconds=0, admin=_Untouchable())

        assert (created, drift) == ([], [])
        assert skipped


class _ComesUp(_Broker):
    """A broker nothing can reach until it has been asked *down* times."""

    def __init__(self, *, down: int) -> None:
        super().__init__()
        self.down = down

    def _answer(self) -> None:
        if self.down:
            self.down -= 1
            raise OSError("no route to host")

    def node_count(self, *, timeout: float = 10.0) -> int:
        self._answer()
        return super().node_count(timeout=timeout)

    def list_topic_names(self, *, timeout: float = 10.0) -> set[str]:
        self._answer()
        return super().list_topic_names(timeout=timeout)


class TestTheWaitWindow:
    @pytest.mark.parametrize(("factor", "replicas"), [(None, 3), (2, 2)])
    def test_a_broker_that_comes_up_late_gets_every_topic_at_full_replication(
        self, plan, declared, factor, replicas
    ):
        broker = _ComesUp(down=1)

        created, _, _ = apply_topics(plan, _settings(factor=factor), wait_seconds=5, admin=broker)

        assert set(created) == declared
        assert broker.replicas == dict.fromkeys(declared, replicas)

    def test_topics_made_before_a_failed_try_are_still_reported(self, plan, declared):
        broker = _Broker(refuse={"main_land"}, relents_after=1)

        created, _, drift = apply_topics(plan, _settings(), wait_seconds=5, admin=broker)

        assert (sorted(created), drift) == (sorted(declared), [])

    def test_a_broker_that_stays_down_is_asked_again_until_the_window_closes(self, plan, declared):
        broker = _Broker(refuse=declared)

        with pytest.raises(BootstrapTopicError, match="the broker refused it"):
            apply_topics(plan, _settings(), wait_seconds=1.2, admin=broker)

        assert broker.lists > 1


class TestTheReplicationFactor:
    @pytest.mark.parametrize(
        ("factor", "brokers", "replicas"),
        [(None, 1, 1), (None, 2, 2), (None, 5, 3), (3, 1, 3), (1, 5, 1)],
        ids=["one-broker", "clamped", "never-raised", "configured-wins", "configured-lower"],
    )
    def test_each_topic_takes_the_configured_factor_else_the_clamped_one(
        self, plan, declared, factor, brokers, replicas
    ):
        broker = _Broker(nodes=brokers)

        apply_topics(plan, _settings(factor=factor), wait_seconds=0, admin=broker)

        assert broker.replicas == dict.fromkeys(declared, replicas)


class TestTheMessageSize:
    """Every bootstrap topic carries the deployment's message size, not the manifest's."""

    def test_each_topic_is_created_at_the_configured_size(self, plan, declared):
        # A managed broker capped at 8 MiB refuses a 16 MiB create, holding the engine NotReady.
        broker = _Broker()
        apply_topics(plan, _settings(size=8_388_608), wait_seconds=0, admin=broker)
        assert {name: c["max.message.bytes"] for name, c in broker.configs.items()} == {
            name: "8388608" for name in declared
        }

    def test_unset_falls_back_to_the_manifest(self, plan):
        manifest = str(_topic_policy().defaults["max_message_bytes"])
        specs = _bootstrap_specs(plan, _settings(), brokers=1)
        assert {s.config["max.message.bytes"] for s in specs} == {manifest}
