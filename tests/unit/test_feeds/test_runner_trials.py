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
from dfe_engine.hunts.rule_batches import PartQueue
from dfe_engine.settings import FeedsSettings
from dfe_engine.sigma.bound_condition import to_yaml
from dfe_engine.sigma.nodes import Constant, Text
from dfe_engine.sigma.plain_sql import Column

TENANTS = ("acme", "big", "bob")
TOO_SLOW = "Code: 159. DB::Exception: Timeout exceeded: elapsed 61 seconds"
NO_COLUMN = (
    "Code: 47. DB::Exception: Unknown expression identifier `kin` in scope SELECT 1 "
    "FROM dfe.main WHERE _org_id IN ('acme', 'big', 'bob'). (UNKNOWN_IDENTIFIER)"
)
VIEW = SourceView("main", "dfe", "main", frozenset({"kind"}))


def rule(*, matching: str = "hit", edited: str | None = None) -> Condition:
    where = f"kind = '{matching}'"
    columns: dict[str | None, Column] = {"kind": Column("kind")}
    block = to_yaml(Constant(True), Text("kind", (matching,)), columns, where)
    return Condition(block, where if edited is None else edited)


class Failing:
    """A ClickHouse that gives each org of a read 3 matches, unless *fault* names a fault."""

    def __init__(
        self,
        fault: Callable[[str], str | None] = lambda _sql: None,
        *,
        events: tuple[int, int, int] = (5, 90, 5),
    ) -> None:
        self.fault = fault
        self.events = events
        self.asked: list[str] = []

    def query(self, sql: str, *, parameters: Any = None, settings: Mapping[str, Any] = {}) -> Any:
        if "max_threads" in sql:
            return SimpleNamespace(result_rows=[[8]])
        self.asked.append(sql)
        if fault := self.fault(sql):
            raise DatabaseError(fault)
        if sql.startswith("SELECT toString"):
            rows = [list(pair) for pair in zip(TENANTS, self.events, strict=True)]
            return SimpleNamespace(result_rows=rows)
        held = [tenant for tenant in TENANTS if f"'{tenant}'" in sql]
        return SimpleNamespace(result_rows=[[1, tenant, 3] for tenant in held])


def count(client: Failing, rules: Mapping[str, Condition], check=lambda: None):
    trials = RunnerTrials(lambda: client, FeedsSettings)
    return trials.count(rules, VIEW, TENANTS, date(2026, 12, 8), check=check)


@pytest.mark.parametrize("seconds", [0, 100_000])
def test_a_tenant_whose_events_take_too_long_leaves_the_others_counted(monkeypatch, seconds):
    now = [0.0]
    monkeypatch.setitem(PartQueue.__init__.__kwdefaults__, "clock", lambda: now[0])

    def fault(sql: str) -> str | None:
        if sql.startswith("SELECT rule") and "'big'" in sql:
            now[0] += seconds
            return TOO_SLOW
        return None

    client = Failing(fault)

    counted = count(client, {"v": rule()})

    assert counted.matches == {"v": {"acme": 3, "bob": 3}}
    assert counted.failed["v"].keys() == {"big"}


BATCHED = {"v": rule(), "w": rule()}
EDITED = {"v": rule(edited="kind = 'a'"), "w": rule(edited="kind = 'b'")}


@pytest.mark.parametrize(
    ("rules", "allowed"),
    [
        *(pytest.param(BATCHED, n, id=f"batched_{n}") for n in range(1, 5)),
        pytest.param(EDITED, 1, id="edited"),
    ],
)
def test_what_ends_a_trial_between_statements_is_said_as_it_is(rules, allowed):
    client = Failing(lambda sql: TOO_SLOW if sql.startswith("SELECT rule") else None)

    def check() -> None:
        if len(client.asked) == allowed:
            raise LeaseLostError("another engine took it")

    with pytest.raises(LeaseLostError, match="another engine took it"):
        count(client, rules, check)

    assert len(client.asked) == allowed


def test_a_statement_that_always_takes_too_long_is_a_miss_of_its_rules_alone():
    client = Failing(lambda sql: TOO_SLOW if "'slow'" in sql else None)

    counted = count(client, {"v": rule(matching="slow"), "w": rule(edited="kind = 'a'")})

    assert counted.failed.keys() == {"v"}
    assert set(counted.failed["v"]) == set(TENANTS)
    assert counted.matches["w"] == {"acme": 5, "big": 90, "bob": 5}


def test_what_a_trial_says_of_a_fault_names_no_tenant():
    fault = "Code: 46. DB::Exception: Unknown function f. In scope _org_id IN ('acme', 'big')"
    client = Failing(lambda sql: fault if "'kin'" in sql else None)

    counted = count(client, {"v": rule(matching="kin")})

    assert set(counted.failed["v"]) == set(TENANTS)
    for said in counted.failed["v"].values():
        assert "code 46" in said
        assert not any(f"'{tenant}'" in said for tenant in TENANTS)


def test_a_source_too_slow_for_every_rule_ends_the_count(monkeypatch):
    now = [0.0]
    monkeypatch.setitem(PartQueue.__init__.__kwdefaults__, "clock", lambda: now[0])
    rules = {f"v{n}": rule(matching=f"m{n}") for n in range(40)}

    def fault(sql: str) -> str | None:
        if not sql.startswith("SELECT rule"):
            return None
        now[0] += 100_000
        return TOO_SLOW

    client = Failing(fault, events=(5, 5, 5))

    counted = count(client, rules)

    assert counted.failed.keys() == rules.keys()
    assert all(missed.keys() == set(TENANTS) for missed in counted.failed.values())
    assert sum(sql.startswith("SELECT rule") for sql in client.asked) == 12


def test_rules_too_slow_to_count_together_are_counted_apart(monkeypatch):
    now = [0.0]
    monkeypatch.setitem(PartQueue.__init__.__kwdefaults__, "clock", lambda: now[0])

    def fault(sql: str) -> str | None:
        if "'hit'" in sql and "'miss'" in sql:
            now[0] += 100_000
            return TOO_SLOW
        return None

    client = Failing(fault, events=(5, 5, 5))

    counted = count(client, {"v": rule(), "w": rule(matching="miss")})

    assert counted.failed == {}
    assert counted.matches == dict.fromkeys(("v", "w"), dict.fromkeys(TENANTS, 3))


@pytest.mark.parametrize(
    ("condition", "why"),
    [
        pytest.param(rule(edited=""), "no where_clause left", id="emptied"),
        pytest.param(
            rule(edited="kind = 'a' SETTINGS max_threads = 1"),
            "may not use SETTINGS",
            id="refused",
        ),
        pytest.param(rule(edited="kin = 'a'"), "identifier 'kin'", id="edit_does_not_run"),
        pytest.param(rule(matching="kin"), "identifier 'kin'", id="does_not_run"),
    ],
)
def test_a_rule_the_runner_would_not_run_is_a_miss_of_that_rule_alone(condition, why):
    client = Failing(lambda sql: NO_COLUMN if "kin = " in sql or "'kin'" in sql else None)

    counted = count(client, {"v": condition, "w": rule()})

    assert counted.failed.keys() == {"v"}
    assert set(counted.failed["v"]) == set(TENANTS)
    for said in counted.failed["v"].values():
        assert why in said
        assert not any(f"'{tenant}'" in said for tenant in TENANTS)
    assert counted.matches["w"] == dict.fromkeys(TENANTS, 3)
