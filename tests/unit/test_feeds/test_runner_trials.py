#  Project:      dfe-engine
#  File:         tests/unit/test_feeds/test_runner_trials.py
#  Purpose:      What a trial makes of statements ClickHouse fails
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A trial against a ClickHouse that fails on cue.

``tests/integration/test_feed_hunt_ch.py`` counts on a real one.
"""

from collections.abc import Callable, Mapping
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from dfe_engine.feeds.lease import LeaseLostError
from dfe_engine.feeds.runner_trials import RunnerTrials
from dfe_engine.feeds.trial import Condition
from dfe_engine.feeds.types import SourceView
from dfe_engine.settings import FeedsSettings
from dfe_engine.sigma.bound_condition import to_yaml
from dfe_engine.sigma.nodes import Constant, Text
from dfe_engine.sigma.plain_sql import Column

TENANTS = ("acme", "big", "bob")
TOO_SLOW = "Code: 159. DB::Exception: Timeout exceeded: elapsed 61 seconds"
VIEW = SourceView("main", "dfe", "main", frozenset({"kind"}))


def rule(where: str = "kind = 'hit'", *, edited: str | None = None) -> Condition:
    columns: dict[str | None, Column] = {"kind": Column("kind")}
    block = to_yaml(Constant(True), Text("kind", ("hit",)), columns, where)
    return Condition(block, where if edited is None else edited)


class Failing:
    """A ClickHouse that gives each org of a read 3 matches, unless *fault* names a fault."""

    def __init__(self, fault: Callable[[str], str | None] = lambda _sql: None) -> None:
        self.fault = fault
        self.asked: list[str] = []

    def query(self, sql: str, *, parameters: Any = None, settings: Mapping[str, Any] = {}) -> Any:
        if "max_threads" in sql:
            return SimpleNamespace(result_rows=[[8]])
        self.asked.append(sql)
        if fault := self.fault(sql):
            raise DatabaseError(fault)
        if sql.startswith("SELECT toString"):
            return SimpleNamespace(result_rows=[["acme", 5], ["big", 90], ["bob", 5]])
        held = [tenant for tenant in TENANTS if f"'{tenant}'" in sql]
        return SimpleNamespace(result_rows=[[1, tenant, 3] for tenant in held])


def count(client: Failing, rules: Mapping[str, Condition], check=lambda: None):
    trials = RunnerTrials(lambda: client, FeedsSettings)
    return trials.count(rules, VIEW, TENANTS, date(2026, 12, 8), check=check)


def test_a_tenant_whose_events_take_too_long_leaves_the_others_counted():
    client = Failing(
        lambda sql: TOO_SLOW if sql.startswith("SELECT rule") and "'big'" in sql else None
    )

    counted = count(client, {"v": rule()})

    assert counted.matches == {"v": {"acme": 3, "bob": 3}}
    assert counted.failed["v"].keys() == {"big"}


@pytest.mark.parametrize("allowed", range(1, 5))
def test_what_ends_a_trial_between_statements_is_said_as_it_is(allowed):
    client = Failing(lambda sql: TOO_SLOW if sql.startswith("SELECT rule") else None)

    def check() -> None:
        if len(client.asked) == allowed:
            raise LeaseLostError("another engine took it")

    with pytest.raises(LeaseLostError, match="another engine took it"):
        count(client, {"v": rule(), "w": rule()}, check)

    assert len(client.asked) == allowed


@pytest.mark.parametrize(
    ("where", "why"),
    [
        pytest.param("", "no where_clause left", id="emptied"),
        pytest.param("kind = 'a' SETTINGS max_threads = 1", "may not use SETTINGS", id="refused"),
        pytest.param("kin = 'a'", "Unknown identifier kin", id="does_not_run"),
    ],
)
def test_an_edit_the_runner_would_not_run_is_a_miss_of_that_rule_alone(where, why):
    client = Failing(lambda sql: "Code: 47. Unknown identifier kin" if "kin = " in sql else None)

    counted = count(client, {"v": rule(edited=where), "w": rule()})

    assert counted.failed.keys() == {"v"}
    assert set(counted.failed["v"]) == set(TENANTS)
    assert all(why in said for said in counted.failed["v"].values())
    assert counted.matches["w"] == dict.fromkeys(TENANTS, 3)
