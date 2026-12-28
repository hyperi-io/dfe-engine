#  Project:      dfe-engine
#  File:         tests/support/batch_rules.py
#  Purpose:      Sigma rules and a hunt of them, built without rule files
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Small Sigma rules over ``_json.kind`` and the hunt that runs them in batches."""

from collections.abc import Collection, Sequence

from dfe_engine.fieldmap.remap_view import json_text
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.rule_batches import BatchRule, group_rules
from dfe_engine.sigma.nodes import Constant, Text
from dfe_engine.sigma.plain_sql import Column

HUNT = "batched"
INTERVAL = 300
KIND = Column(json_text("kind"))


def batch_rule(
    rule_id: str,
    db: str,
    kind: str = "",
    *,
    column: Column = KIND,
    orgs: Sequence[str] = ("acme",),
    held: Collection[str] = (),
) -> BatchRule:
    """A rule matching the events whose *column* is *kind*, its own id unless given.

    It is for *orgs*, whose tenant ids are their names, less those *held*.
    """
    name = "kind" if column is KIND else rule_id
    return BatchRule(
        rule_id=rule_id,
        name=f"Rule {rule_id}",
        severity="high",
        source=(db, "main"),
        target=(db, "detection"),
        log_source=Constant(True),
        condition=Text(name, (kind or rule_id,)),
        fields={name: column},
        tenant_ids=tuple(orgs),
        held=frozenset(held),
    )


def batch_spec(
    rules: Sequence[BatchRule],
    *,
    cap: int = 1000,
    interval: int = INTERVAL,
    timestamp_field: str = "_timestamp_load",
) -> HuntSpec:
    """The hunt that runs *rules* for their orgs."""
    orgs = sorted({org for rule in rules for org in rule.tenant_ids})
    return HuntSpec(
        hunt_id=HUNT,
        interval_seconds=interval,
        batches=group_rules(rules, hunt_id=HUNT, cap=cap, timestamp_field=timestamp_field),
        timestamp_field=timestamp_field,
        customers=orgs,
        tenant_ids=orgs,
    )
