#  Project:      dfe-engine
#  File:         tests/unit/test_conftest_guards.py
#  Purpose:      The suite's guards leave nothing behind for the next test
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The suite's guards leave nothing behind for the next test."""

import pytest

import dfe_engine.clickhouse.bootstrap as bootstrap
import dfe_engine.governance.ch as rbac
import dfe_engine.governance.ch.bootstrap as rbac_bootstrap
import dfe_engine.governance.ch.reconciler as reconciler
import dfe_engine.kafka.topics as topics
import dfe_engine.source.view_converge as view_converge

GUARDED = [
    (bootstrap, "bootstrap_clickhouse"),
    (topics, "AdminClient"),
    (rbac, "ch_admin_client"),
    (rbac_bootstrap, "ch_admin_client"),
    (view_converge, "platform_probe"),
    (reconciler, "fence_tables"),
]


@pytest.fixture(scope="module", autouse=True)
def _each_name_is_put_back():
    before = [getattr(module, name) for module, name in GUARDED]
    yield
    assert [getattr(module, name) for module, name in GUARDED] == before


@pytest.mark.parametrize(("module", "name"), GUARDED)
def test_a_stand_in_for_a_guarded_name_ends_with_its_test(monkeypatch, module, name):
    guard = getattr(module, name)
    monkeypatch.setattr(module, name, None)
    assert guard is not None
