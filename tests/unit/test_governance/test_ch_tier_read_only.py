#  Project:      dfe-engine
#  File:         tests/unit/test_governance/test_ch_tier_read_only.py
#  Purpose:      Which ClickHouse tiers a group may hold, and how its choice reaches the binding
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A group holds a tier only when ClickHouse holds that tier read only."""

import pytest

from dfe_engine.auth.groups import Group
from dfe_engine.governance.ch.bindings import derive_group_bindings
from dfe_engine.governance.ch.models import ChTier, default_tiers
from dfe_engine.settings import QueryViewSettings


def test_every_catalogue_tier_a_group_may_hold_is_read_only():
    allowed = [tier for tier in default_tiers() if tier.read_only_refusal() is None]

    assert [tier.name for tier in allowed] == [
        "analyst_tier_1",
        "analyst_tier_2",
        "analyst_tier_3",
    ]
    for tier in allowed:
        assert tier.settings["readonly"] in (1, 2)
        assert tier.grants == ["SELECT ON {db}.*"]


@pytest.mark.parametrize(
    ("changes", "want"),
    [
        ({}, None),
        ({"grants": ["SELECT ON dfe.events", "SELECT(a, b) ON `my-db`.*"]}, None),
        ({"kind": "hunt"}, "analyst"),
        ({"settings": {}}, "readonly"),
        ({"settings": {"readonly": 0}}, "readonly"),
        ({"settings": {"readonly": {"value": 2, "min": 0, "max": 2}}}, "readonly"),
        ({"grants": ["SELECT ON dfe.*", "INSERT ON dfe.*"]}, "INSERT"),
        ({"grants": ["SELECT, INSERT ON dfe.*"]}, "INSERT"),
        ({"grants": ["SELECT ON dfe.*, ALTER ON dfe.*"]}, "ALTER"),
        ({"grants": ["SELECT ON dfe.* WITH GRANT OPTION"]}, "GRANT OPTION"),
        ({"grants": ["SELECT ON *.*"]}, "SELECT ON"),
        ({"grants": ["ALL ON dfe.*"]}, "ALL"),
        ({"grants": ["URL ON *.*"]}, "URL"),
    ],
)
def test_a_tier_that_could_write_is_refused(changes, want):
    fields = {"name": "t", "grants": ["SELECT ON dfe.*"], "settings": {"readonly": 2}} | changes

    refusal = ChTier(**fields).read_only_refusal()

    assert refusal is None if want is None else want in (refusal or "")


@pytest.mark.parametrize("tier", ["", "analyst_tier_3"])
def test_the_binding_carries_the_groups_tier(tier):
    group = Group(name="soc", roles=["data_analyst"], ch_tier=tier)

    (binding,) = derive_group_bindings([group], [])

    assert binding.tier == tier


def test_direct_sql_is_off_by_default():
    assert QueryViewSettings().direct_sql.enabled is False
