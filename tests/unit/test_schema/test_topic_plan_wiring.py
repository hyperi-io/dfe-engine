#  Project:      dfe-engine
#  File:         tests/unit/test_schema/test_topic_plan_wiring.py
#  Purpose:      Pin what the topic half of the schema plan is rendered for
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The two facts the bootstrap topic set is rendered against: tiering, and size.

The renderer must be handed a fact about the deployment, never a value the engine
already had from config, or the render agrees with the config and never with the bus.

``kafka_tiered_storage`` must reach the renderer, or the landing topic is created
without ``remote.storage.enable`` on every deployment that tiers.

``broker_count`` clamps the declared replication factor and never raises it.
"""

from __future__ import annotations

import pytest

from dfe_engine.schema.plan import build_plan
from dfe_engine.settings import load_settings

TIERED_KEY = "remote.storage.enable"


@pytest.fixture
def settings():
    return load_settings().model_copy(deep=True)


def _landing(plan):
    """The landing topic the bootstrap set declares."""
    landing = [obj for obj in plan.topics() if obj.topic and obj.topic.get("kind") == "landing"]
    assert landing, "the manifest declares no landing topic"
    return landing[0].topic


# -- tiered storage ----------------------------------------------------------


def test_the_landing_topic_carries_the_tiering_key_when_the_deployment_tiers(settings):
    """The kwarg reaches the renderer, which is what the fixed call list blocked."""
    topic = _landing(build_plan(settings=settings, kafka_tiered_storage=True))
    assert topic["config"].get(TIERED_KEY) == "true"


def test_the_tiering_key_is_absent_rather_than_false_when_it_is_off(settings):
    """Absent, not negated: a false here would fight a broker that does tier."""
    topic = _landing(build_plan(settings=settings, kafka_tiered_storage=False))
    assert TIERED_KEY not in topic["config"]


def test_tiered_storage_is_off_unless_the_deployment_says_otherwise(settings):
    assert settings.kafka.tiered_storage is False


def test_the_env_var_sets_the_dial(monkeypatch):
    monkeypatch.setenv("DFE_ENGINE_KAFKA_TIERED_STORAGE", "true")
    assert load_settings().kafka.tiered_storage is True


# -- broker count ------------------------------------------------------------


def test_the_replication_factor_is_clamped_to_the_brokers_there_are(settings):
    """One broker gets one replica, whatever the manifest declares."""
    assert _landing(build_plan(settings=settings, broker_count=1))["replication_factor"] == 1


def test_a_bigger_bus_keeps_the_declared_factor(settings):
    """The clamp reduces. It never raises past what the manifest asked for."""
    declared = _landing(build_plan(settings=settings, broker_count=99))["replication_factor"]
    assert declared > 1
    assert (
        _landing(build_plan(settings=settings, broker_count=declared))["replication_factor"]
        == declared
    )
