#  Project:      dfe-engine
#  File:         tests/integration/test_hunt_batches.py
#  Purpose:      A hunt's Sigma rules share statements and lose no detection, on ClickHouse
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Sigma rules in batches, run by the worker as the runner's own user.

A rule here tests ``_json.kind``, so a test names the events it expects each rule to find.
A rule at fault is one whose field is read by an expression that fails.
"""

import json
import re
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from dfe_engine.hunts import worker as worker_module
from dfe_engine.hunts.ch_coordinator import ChCoordinator
from dfe_engine.hunts.delivery import MatchNotifier
from dfe_engine.hunts.hunt_output import HuntResultSchema
from dfe_engine.hunts.hunt_spec import HuntStatement
from dfe_engine.hunts.rule_batches import HuntFaultError, group_rules, window_parameters
from dfe_engine.hunts.rule_condition import refuse_labels
from dfe_engine.hunts.run_status import read_missed_rules, read_rule_executions, read_run_status
from dfe_engine.hunts.runner import HuntFailures, HuntRunner
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.sigma.nodes import Regex
from dfe_engine.sigma.plain_sql import Column
from tests.support.batch_rules import HUNT, INTERVAL, KIND, batch_rule, batch_spec
from tests.support.lab_clock import LabClock
from tests.support.recording_metrics import RecordingManager
from tests.support.webhook import Webhook

FIRE = int(time.time()) // INTERVAL * INTERVAL
NIL = UUID(int=0)

# Each field is read by an expression ClickHouse fails on.
TOO_BIG = Column("toString(length(arrayMap(x -> toString(x), range(100000000 + length(_org_id)))))")
TOO_SLOW = Column(
    "(SELECT toString(count()) FROM numbers(1000000000000) WHERE sipHash64(number) = 0)"
)
DROPPED = Column("`dropped`")


def _land(
    client, db, kinds, *, org="acme", at=FIRE - 60, loaded=None, events=None, extra=None
) -> list[UUID]:
    """Land one event a kind, of time *at* and loaded then or at *loaded*, and return their ids."""
    ids = list(events or [uuid4() for _ in kinds])
    when, load = (datetime.fromtimestamp(time_, UTC) for time_ in (at, loaded or at))
    client.insert(
        f"{db}.main",
        [
            [when, load, org, event, json.dumps({"kind": kind} | (extra or {}))]
            for event, kind in zip(ids, kinds, strict=True)
        ],
        column_names=["_timestamp", "_timestamp_load", "_org_id", "_uuid", "_json"],
    )
    return ids


def _detections(client, db) -> Counter[tuple[str, str, UUID]]:
    """The hunt's detections by rule, org and event, a summary row under the nil id."""
    rows = client.query(
        f"SELECT rule_id, _org_id, matched_uuid FROM `{db}`.detection WHERE hunt_name = '{HUNT}'"
    ).result_rows
    return Counter((str(rule), str(org), event) for rule, org, event in rows)


def _misses(client, db, status="failed") -> dict[str, str]:
    rows = client.query(
        f"SELECT hunt_id, error FROM `{db}`.hunt_run WHERE startsWith(hunt_id, '{HUNT}::') "
        f"AND status = '{status}' AND error != ''"
    ).result_rows
    return {str(key).removeprefix(f"{HUNT}::"): str(error) for key, error in rows}


@pytest.fixture
def coord(ch_client, dfe_db) -> ChCoordinator:
    return ChCoordinator(ch_client, database=dfe_db)


@pytest.fixture
def worker(hunt_client, coord) -> HuntWorker:
    return HuntWorker(hunt_client, coord, failures=HuntFailures())


def test_rules_that_share_a_statement_each_find_their_own_events(
    ch_client, hunt_client, dfe_db, worker, coord
):
    big = "x" * 1000
    events = _land(ch_client, dfe_db, ["r1", "r2", "r1", "other"], extra={"big": big})
    spec = batch_spec([replace(batch_rule(f"r{n}", dfe_db), severity="low") for n in range(5)])

    worker.run(spec, FIRE)

    assert _detections(ch_client, dfe_db) == Counter(
        [("r1", "acme", events[0]), ("r2", "acme", events[1]), ("r1", "acme", events[2])]
    )
    row = ch_client.query(
        "SELECT rule_name, severity, source_table, _timestamp_load, _json.big "
        f"FROM `{dfe_db}`.detection WHERE rule_id = 'r2'"
    ).result_rows
    loaded = datetime.fromtimestamp(FIRE - 60, UTC).replace(tzinfo=row[0][3].tzinfo)
    assert row == [("Rule r2", "low", "main", loaded, big)]
    assert coord.get_watermark(HUNT) == FIRE
    [part] = spec.batches[0].parts(spec.batches[0].rules)[0]
    plan = hunt_client.query(
        f"EXPLAIN header = 1 {part.sql}", parameters=window_parameters(0, FIRE)
    ).result_rows
    text = "\n".join(line for (line,) in plan)
    assert "_json.kind" in text
    assert not re.search(r"\b_json (JSON|Nullable\(JSON)", text), text


def test_a_noisy_rule_takes_one_cap_an_org_and_leaves_a_quiet_one_whole(
    ch_client, dfe_db, worker, coord
):
    for org, count in (("acme", 9), ("bob", 4)):
        _land(ch_client, dfe_db, ["noisy"] * count, org=org)
    quiet = _land(ch_client, dfe_db, ["quiet"] * 3)
    spec = batch_spec(
        [batch_rule(name, dfe_db, orgs=("acme", "bob")) for name in ("noisy", "quiet")], cap=4
    )

    worker.run(spec, FIRE)

    found = _detections(ch_client, dfe_db)
    assert max(found.values()) == 1
    assert Counter((rule, org, event == NIL) for rule, org, event in found) == {
        ("noisy", "acme", False): 4,
        ("noisy", "acme", True): 1,
        ("noisy", "bob", False): 4,
        ("quiet", "acme", False): 3,
    }
    assert {event for rule, _org, event in found if rule == "quiet"} == set(quiet)
    [[summary]] = ch_client.query(
        f"SELECT toJSONString(_json) FROM `{dfe_db}`.detection WHERE matched_uuid = '{NIL}'"
    ).result_rows
    counts = {name: int(value) for name, value in json.loads(summary).items() if name != "rule_id"}
    assert counts == {"dfe_capped": 1, "matched": 9, "written": 4}


def test_the_longest_labels_a_rule_may_have_are_stored_and_summarised(
    ch_client, dfe_db, worker, coord
):
    """At a cap of one, so its summary row has them too."""
    _land(ch_client, dfe_db, ["r"] * 2)
    tags = tuple(f"{n:03}" + "%" * 253 for n in range(100))
    rule = replace(batch_rule("r", dfe_db), name="&" * 1024, author="\u00e9" * 2048, tags=tags)
    assert refuse_labels(rule.name, rule.author, tags) is None

    worker.run(batch_spec([rule], cap=1), FIRE)

    says = {"rule_name": rule.name, "rule_author": rule.author, "rule_tags": list(tags)}
    # A dfe-schemas release may be older than the last two.
    says = {
        name: said for name, said in says.items() if name in HuntResultSchema().insert_columns()
    }
    stored = ch_client.query(f"SELECT {', '.join(says)} FROM `{dfe_db}`.detection").result_rows
    assert stored == [tuple(says.values())] * 2
    assert _misses(ch_client, dfe_db) == {}


def test_an_event_stored_twice_counts_once_towards_the_cap(ch_client, dfe_db, worker):
    events = _land(ch_client, dfe_db, ["r"] * 4)
    _land(ch_client, dfe_db, ["r"] * 4, events=events, at=FIRE - 50)

    worker.run(batch_spec([batch_rule("r", dfe_db)], cap=4), FIRE)

    assert _detections(ch_client, dfe_db) == Counter(("r", "acme", event) for event in events)


@pytest.mark.parametrize(
    ("happened", "loaded"), [(0, 30), (30, 0)], ids=["loaded-later", "happened-later"]
)
def test_two_rows_of_one_id_are_copied_each_for_the_rule_it_matched(
    ch_client, dfe_db, worker, happened, loaded
):
    """Only a row with the same times as well as the same id is the same row."""
    [event] = _land(ch_client, dfe_db, ["a"], extra={"row": "first"})
    _land(
        ch_client,
        dfe_db,
        ["b"],
        events=[event],
        at=FIRE - 60 + happened,
        loaded=FIRE - 60 + loaded,
        extra={"row": "second"},
    )

    worker.run(batch_spec([batch_rule("a", dfe_db), batch_rule("b", dfe_db)]), FIRE)

    rows = ch_client.query(
        f"SELECT rule_id, _json.kind, _json.row FROM `{dfe_db}`.detection ORDER BY rule_id"
    ).result_rows
    assert rows == [("a", "a", "first"), ("b", "b", "second")]


def test_a_late_event_is_found_for_a_rule_that_was_at_its_cap(ch_client, dfe_db, worker):
    events = _land(ch_client, dfe_db, ["r"] * 3, at=FIRE - 10)
    spec = batch_spec([batch_rule("r", dfe_db)], cap=3)
    worker.run(spec, FIRE)
    late = _land(ch_client, dfe_db, ["r"], at=FIRE - 20)

    worker.run(spec, FIRE + INTERVAL)

    assert _detections(ch_client, dfe_db) == Counter(
        ("r", "acme", event) for event in events + late
    )


@pytest.mark.parametrize("column", ["_timestamp", "seen"])
def test_a_hunt_over_event_time_finds_what_it_stored_by_that_time(
    ch_client, dfe_db, worker, column
):
    """The next fire reads the event again, and its load time is outside both windows."""
    ch_client.command(
        f"ALTER TABLE `{dfe_db}`.main ADD COLUMN seen DateTime64(3) DEFAULT _timestamp"
    )
    [event] = _land(ch_client, dfe_db, ["r"], loaded=FIRE + 3 * INTERVAL)
    spec = batch_spec([batch_rule("r", dfe_db)], timestamp_field=column)

    for fire in (FIRE, FIRE + INTERVAL):
        worker.run(spec, fire)

    assert _detections(ch_client, dfe_db) == Counter([("r", "acme", event)])
    written = ch_client.query(
        f"SELECT rows_written FROM `{dfe_db}`.hunt_run WHERE status = 'completed' ORDER BY fire"
    )
    assert written.result_rows == [(1,), (0,)]


def test_one_event_id_in_two_orgs_is_two_events(ch_client, dfe_db, worker):
    events = _land(ch_client, dfe_db, ["r"])
    _land(ch_client, dfe_db, ["r"], org="bob", events=events)

    worker.run(batch_spec([batch_rule("r", dfe_db, orgs=("acme", "bob"))]), FIRE)

    assert _detections(ch_client, dfe_db) == Counter([("r", o, events[0]) for o in ("acme", "bob")])


def test_each_rule_reads_its_own_orgs_less_those_it_is_held_for(ch_client, dfe_db, worker):
    """Rules for the same orgs share a read, whichever of them each is held for."""
    for org in ("acme", "bob", "outsider"):
        _land(ch_client, dfe_db, ["a", "b", "c"], org=org)
    spec = batch_spec(
        [
            batch_rule("a", dfe_db, orgs=("acme", "bob"), held={"bob"}),
            batch_rule("b", dfe_db, orgs=("acme", "bob")),
            batch_rule("c", dfe_db, orgs=("bob",)),
        ]
    )

    worker.run(spec, FIRE)

    assert [list(group.rules) for group in spec.batches] == [["a", "b"], ["c"]]
    found = {(rule, org) for rule, org, _event in _detections(ch_client, dfe_db)}
    assert found == {("a", "acme"), ("b", "acme"), ("b", "bob"), ("c", "bob")}


def test_rules_held_for_more_orgs_than_a_form_field_takes_still_read(ch_client, dfe_db, worker):
    """ClickHouse refuses more than 128 KiB of SQL sent beside external data."""
    orgs = tuple(f"org{n:05}-{'x' * 50}" for n in range(1000))
    [event] = _land(ch_client, dfe_db, ["r3"], org=orgs[0])
    _land(ch_client, dfe_db, ["r3"], org=orgs[1])
    rules = [batch_rule(f"r{n}", dfe_db, orgs=orgs, held=orgs[1:]) for n in range(8)]

    worker.run(batch_spec(rules), FIRE)

    assert _detections(ch_client, dfe_db) == Counter([("r3", orgs[0], event)])


def test_a_group_with_no_cap_counts_every_event_once_stored_or_not(
    ch_client, hunt_client, dfe_db, worker
):
    events = _land(ch_client, dfe_db, ["r"] * 4)
    _land(ch_client, dfe_db, ["r"] * 4, events=events, at=FIRE - 50)
    _land(ch_client, dfe_db, ["r"], org="bob")
    rules = [batch_rule("r", dfe_db, orgs=("acme", "bob"), held={"bob"})]
    worker.run(batch_spec(rules, cap=2), FIRE)

    [group] = group_rules(rules, hunt_id="", cap=None, timestamp_field="_timestamp_load")
    [part] = group.parts(group.rules)[0]
    window = window_parameters(FIRE - INTERVAL, FIRE)
    rows = hunt_client.query(part.sql, parameters=window).result_rows

    assert [(one.rule.rule_id, one.org, one.matches) for one in part.found(rows)] == [
        ("r", "acme", 4)
    ]
    assert hunt_client.query(group.probe_sql, parameters=window).result_rows == [(9,)]


@pytest.mark.parametrize(
    ("bad", "says"),
    [
        pytest.param({"column": TOO_BIG}, "memory limit", id="too-heavy-to-read"),
        pytest.param({"column": DROPPED}, "dropped", id="dropped-column"),
        pytest.param({"column": TOO_SLOW}, "Timeout exceeded", id="too-slow"),
        pytest.param({"condition": Regex("kind", "(")}, "regular expression", id="bad-pattern"),
    ],
)
def test_a_rule_that_fails_by_itself_misses_and_stops_no_other(
    ch_client, hunt_params, hunt_client, dfe_db, worker, coord, monkeypatch, bad, says
):
    ch_client.command(f"ALTER USER {hunt_params['username']} SETTINGS max_memory_usage = 400000000")
    if says == "Timeout exceeded":
        monkeypatch.setattr(worker_module, "statement_seconds", lambda *_window: 3)
    events = _land(ch_client, dfe_db, ["r7", "r500", "r999"])
    rules = [batch_rule(f"r{n}", dfe_db) for n in range(1000)]
    column, others = bad.get("column", KIND), {k: v for k, v in bad.items() if k != "column"}
    rules.insert(400, replace(batch_rule("bad", dfe_db, column=column), **others))

    worker.run(batch_spec(rules), FIRE)

    assert _detections(ch_client, dfe_db) == Counter(
        (rule, "acme", event) for rule, event in zip(("r7", "r500", "r999"), events, strict=True)
    )
    [(missed, reason)] = _misses(ch_client, dfe_db).items()
    assert missed == "bad"
    assert says in reason, reason
    assert coord.get_watermark(HUNT) == FIRE


def test_an_org_whose_events_no_rule_can_read_misses_by_itself(
    ch_client, hunt_params, dfe_db, worker, coord
):
    ch_client.command(f"ALTER USER {hunt_params['username']} SETTINGS max_memory_usage = 400000000")
    heavy = "range(if(toString(_org_id) = 'big', 100000000, 1))"
    column = Column(
        f"concat({KIND.text}, substring('x', 1 + length(arrayMap(x -> toString(x), {heavy}))))"
    )
    _land(ch_client, dfe_db, ["r0", "r1", "r0"], org="big")
    [event] = _land(ch_client, dfe_db, ["r1"])
    rules = [batch_rule(f"r{n}", dfe_db, orgs=("acme", "big")) for n in range(2)]
    rules = [replace(rule, fields={"kind": column}) for rule in rules]

    for fire in (FIRE, FIRE + INTERVAL):
        worker.run(batch_spec(rules), fire)

        assert coord.get_watermark(HUNT) == fire
    assert _detections(ch_client, dfe_db) == Counter([("r1", "acme", event)])
    missed = ch_client.query(
        f"SELECT DISTINCT hunt_id, status, position(error, ': for 1 of its 2 orgs: ') > 0, "
        f"position(error, 'big') FROM `{dfe_db}`.hunt_run WHERE startsWith(hunt_id, '{HUNT}::') "
        "ORDER BY hunt_id"
    ).result_rows
    assert missed == [(f"{HUNT}::r{n}", "completed", 1, 0) for n in range(2)]


def test_a_rule_that_finds_too_much_for_one_result_is_read_for_fewer_orgs(
    ch_client, dfe_db, worker, monkeypatch
):
    limits = {**worker_module.READ_LIMITS, "max_result_bytes": 2000}
    monkeypatch.setattr(worker_module, "READ_LIMITS", limits)
    orgs = [f"org{n}" for n in range(8)]
    events = {org: _land(ch_client, dfe_db, ["r"] * 15, org=org) for org in orgs}

    worker.run(batch_spec([batch_rule("r", dfe_db, orgs=orgs)]), FIRE)

    assert len(worker._parts[HUNT].parts) > 1
    assert _detections(ch_client, dfe_db) == Counter(
        ("r", org, event) for org in orgs for event in events[org]
    )
    assert _misses(ch_client, dfe_db) == {}


def test_a_rule_past_the_runners_memory_setting_misses_and_stops_no_other(
    ch_client, hunt_client, dfe_db, coord
):
    worker = HuntWorker(hunt_client, coord, failures=HuntFailures(), max_memory=400_000_000)
    events = _land(ch_client, dfe_db, ["r0", "bad"])

    worker.run(
        batch_spec([batch_rule("r0", dfe_db), batch_rule("bad", dfe_db, column=TOO_BIG)]), FIRE
    )

    assert _detections(ch_client, dfe_db) == Counter([("r0", "acme", events[0])])
    assert "memory limit" in _misses(ch_client, dfe_db)["bad"]


def test_a_shortage_of_the_servers_memory_holds_the_window(
    ch_client, hunt_params, dfe_db, worker, coord
):
    """The same rule past a limit every statement shares, which another could have used up."""
    user = hunt_params["username"]
    ch_client.command(f"ALTER USER {user} SETTINGS max_memory_usage_for_user = 400000000")
    events = _land(ch_client, dfe_db, ["r0", "bad"])
    spec = batch_spec([batch_rule("r0", dfe_db), batch_rule("bad", dfe_db, column=TOO_BIG)])

    with pytest.raises(HuntFaultError, match="can't run the hunt now"):
        worker.run(spec, FIRE)

    assert coord.get_watermark(HUNT) is None
    assert _misses(ch_client, dfe_db) == {}
    worker.run(batch_spec([batch_rule("r0", dfe_db), batch_rule("bad", dfe_db)]), FIRE)
    assert _detections(ch_client, dfe_db) == Counter(
        [("r0", "acme", events[0]), ("bad", "acme", events[1])]
    )


def test_a_rule_too_heavy_to_write_misses_and_stops_no_other(
    ch_client, hunt_params, dfe_db, worker, coord
):
    ch_client.command(f"ALTER USER {hunt_params['username']} SETTINGS max_memory_usage = 400000000")
    for _ in range(12):
        _land(ch_client, dfe_db, ["heavy"], extra={"blob": "x" * 40_000_000})
    events = _land(ch_client, dfe_db, ["light"] * 3)
    [other] = _land(ch_client, dfe_db, ["heavy"], org="beta")
    orgs = ("acme", "beta")

    worker.run(
        batch_spec([batch_rule(kind, dfe_db, orgs=orgs) for kind in ("heavy", "light")]), FIRE
    )

    found = _detections(ch_client, dfe_db)
    assert {event for rule, _org, event in found if rule == "light"} == set(events)
    assert ("heavy", "beta", other) in found
    miss = _misses(ch_client, dfe_db, "completed")["heavy"]
    assert "for 1 of its 2 orgs" in miss
    assert "memory limit" in miss
    assert coord.get_watermark(HUNT) == FIRE


def test_a_rule_whose_rows_are_refused_leaves_a_row_that_says_so(ch_client, dfe_db, worker, coord):
    """The table takes the row in their place, so the rule is at fault and not the table."""
    _land(ch_client, dfe_db, ["r"] * 3)
    ch_client.command(
        f"ALTER TABLE `{dfe_db}`.detection ADD CONSTRAINT shut CHECK matched_uuid = '{NIL}'"
    )

    worker.run(batch_spec([batch_rule("r", dfe_db)]), FIRE)

    assert _detections(ch_client, dfe_db) == Counter([("r", "acme", NIL)])
    [[record]] = ch_client.query(
        f"SELECT toJSONString(_json) FROM `{dfe_db}`.detection WHERE rule_id = 'r'"
    ).result_rows
    said = json.loads(record)
    assert (int(said["matched"]), int(said["written"])) == (3, 0)
    assert "469" in said["error"]
    assert "469" in _misses(ch_client, dfe_db)["r"]
    assert coord.get_watermark(HUNT) == FIRE


@pytest.mark.parametrize("fires", [(FIRE, FIRE + INTERVAL), (FIRE + INTERVAL, FIRE)])
def test_the_earliest_of_two_first_fires_pinned_at_once_stands(
    ch_client, dfe_db, monkeypatch, fires
):
    """Neither runner saw the other's, and a merge keeps the same one."""
    coord = ChCoordinator(ch_client, database=dfe_db)
    with monkeypatch.context() as blind:
        blind.setattr(coord, "get_safe_horizon_mark", lambda *_: None)
        for fire in fires:
            assert coord.pin_first_fire(HUNT, fire) == fire

    assert coord.pin_first_fire(HUNT, FIRE + 9 * INTERVAL) == FIRE
    ch_client.command(f"OPTIMIZE TABLE `{dfe_db}`.hunt_watermark FINAL")
    assert coord.pin_first_fire(HUNT, FIRE + 9 * INTERVAL) == FIRE


class Behind:
    """A client whose replica lacks an event for its next *writes* writes, and then has it."""

    def __init__(self, client, hide, show, writes: int) -> None:
        self._client = client
        self._hide, self._show = hide, show
        self._writes = writes

    def __getattr__(self, name):
        return getattr(self._client, name)

    def command(self, sql, **kwargs):
        if "dfe_found" not in sql or self._writes < 0:
            return self._client.command(sql, **kwargs)
        if self._writes:
            self._hide()
        else:
            self._show()
        self._writes -= 1
        return self._client.command(sql, **kwargs)


@pytest.mark.parametrize("behind_for", [1, 2])
def test_a_write_that_finds_fewer_events_than_its_read_is_tried_again_then_holds(
    ch_client, hunt_client, dfe_db, coord, behind_for
):
    events = _land(ch_client, dfe_db, ["r"] * 3)
    client = Behind(
        hunt_client,
        lambda: ch_client.command(f"DELETE FROM `{dfe_db}`.main WHERE _uuid = '{events[0]}'"),
        lambda: _land(ch_client, dfe_db, ["r"], events=events[:1]),
        behind_for,
    )
    worker = HuntWorker(client, coord)
    spec = batch_spec([batch_rule("r", dfe_db)])

    if behind_for == 2:
        with pytest.raises(HuntFaultError, match="1 of 3 matches weren't stored"):
            worker.run(spec, FIRE)
        assert coord.get_watermark(HUNT) is None
        _land(ch_client, dfe_db, ["r"], events=events[:1])

    assert worker.run(spec, FIRE) == coord.get_watermark(HUNT) == FIRE
    assert _detections(ch_client, dfe_db) == Counter(("r", "acme", event) for event in events)
    [run] = read_run_status(ch_client, dfe_db, [HUNT], now=FIRE).values()
    assert run.last_run_rows == 3


def test_a_table_that_is_gone_holds_the_window(ch_client, dfe_db, worker, coord):
    ch_client.command(f"RENAME TABLE `{dfe_db}`.main TO `{dfe_db}`.away")
    spec = batch_spec([batch_rule("a", dfe_db), batch_rule("b", dfe_db)])

    with pytest.raises(HuntFaultError, match="can't be read"):
        worker.run(spec, FIRE)

    assert coord.get_watermark(HUNT) is None
    assert _misses(ch_client, dfe_db) == {}
    ch_client.command(f"RENAME TABLE `{dfe_db}`.away TO `{dfe_db}`.main")
    [event] = _land(ch_client, dfe_db, ["a"])
    worker.run(spec, FIRE)
    assert _detections(ch_client, dfe_db) == Counter([("a", "acme", event)])


def test_a_hunt_with_nothing_to_run_completes_its_fires(ch_client, dfe_db, worker, coord):
    _land(ch_client, dfe_db, ["a"])
    unplaced = {"r": "the hunt holds no tenant ids for bob"}
    idle = batch_spec([]).model_copy(update={"idle": True, "missed_rules": unplaced})

    assert worker.run(idle, FIRE) == coord.get_watermark(HUNT) == FIRE

    assert not _detections(ch_client, dfe_db)
    assert unplaced["r"] in _misses(ch_client, dfe_db)["r"]


@pytest.mark.parametrize("count", [1, 3])
def test_rules_that_all_fail_to_read_miss_and_the_window_moves(
    ch_client, dfe_db, worker, coord, count
):
    names = [f"bad{n}" for n in range(count)]

    worker.run(batch_spec([batch_rule(n, dfe_db, column=DROPPED) for n in names]), FIRE)

    assert sorted(_misses(ch_client, dfe_db)) == names
    assert coord.get_watermark(HUNT) == FIRE


@pytest.mark.parametrize("others", [[], ["quiet"], ["quiet", "loud"]], ids=["one", "two", "three"])
def test_a_results_table_that_takes_nothing_holds_the_window(
    ch_client, dfe_db, worker, coord, others
):
    """A rule with no match can't show that the table takes a detection."""
    table = f"`{dfe_db}`.detection"
    events = _land(ch_client, dfe_db, ["r", "loud"])
    spec = batch_spec([batch_rule(name, dfe_db) for name in ("r", *others)])
    ch_client.command(f"ALTER TABLE {table} ADD CONSTRAINT shut CHECK rule_id = ''")

    with pytest.raises(HuntFaultError, match="takes no row"):
        worker.run(spec, FIRE)

    assert _misses(ch_client, dfe_db) == {}
    assert coord.get_watermark(HUNT) is None
    ch_client.command(f"ALTER TABLE {table} DROP CONSTRAINT shut")
    worker.run(spec, FIRE)
    want = [("r", "acme", events[0]), *([("loud", "acme", events[1])] if "loud" in others else [])]
    assert _detections(ch_client, dfe_db) == Counter(want)


class Counting:
    """A client that keeps the rules each read asked for."""

    def __init__(self, client, rules) -> None:
        self._client = client
        self._rules = rules
        self.reads: list[set[str]] = []

    def __getattr__(self, name):
        return getattr(self._client, name)

    def query(self, sql, **kwargs):
        if "groupArraySorted" in sql:
            self.reads.append({rule for rule in self._rules if f"'{rule}'" in sql})
        return self._client.query(sql, **kwargs)


def test_a_rule_that_missed_rests_until_it_is_edited(ch_client, hunt_client, dfe_db, coord):
    good = [batch_rule("a", dfe_db), batch_rule("b", dfe_db)]
    counting = Counting(hunt_client, ("a", "b", "bad"))
    worker = HuntWorker(counting, coord, failures=HuntFailures())
    spec = batch_spec([*good, batch_rule("bad", dfe_db, column=DROPPED)])
    worker.run(spec, FIRE)
    counting.reads.clear()

    # The first rest is one interval and the second is two, so the third fire leaves it out.
    for fire in (1, 2):
        worker.run(spec, FIRE + fire * INTERVAL)
    # The others share one read again from the fire after it was found.
    assert counting.reads == [{"a", "b"}, {"bad"}, {"a", "b"}]
    assert (
        len(
            ch_client.query(
                f"SELECT fire FROM `{dfe_db}`.hunt_run WHERE hunt_id = '{HUNT}::bad'"
            ).result_rows
        )
        == 3
    )
    counting.reads.clear()

    worker.run(batch_spec([*good, batch_rule("bad", dfe_db)]), FIRE + 3 * INTERVAL)
    assert counting.reads == [{"a", "b", "bad"}]


def test_a_rules_page_shows_its_own_miss_and_the_others_show_their_hunts_fire(
    ch_client, hunt_client, dfe_db, coord
):
    metrics = RecordingManager()
    worker = HuntWorker(hunt_client, coord, metrics=HuntRunnerMetrics(metrics))
    _land(ch_client, dfe_db, ["a"])
    bad = batch_rule("bad", dfe_db, column=DROPPED)
    worker.run(batch_spec([batch_rule("a", dfe_db), bad]), FIRE)

    def shown(rule: str) -> list[tuple[str, int, str, int]]:
        rows, total = read_rule_executions(ch_client, dfe_db, rule, [HUNT], limit=9, offset=0)
        assert total == len(rows)
        return [(row.hunt_id, row.fire, row.status, row.rows_returned) for row in rows]

    assert shown("a") == [(HUNT, FIRE, "completed", 1)]
    assert shown("bad") == [(HUNT, FIRE, "failed", 0)]
    assert list(read_missed_rules(ch_client, dfe_db, HUNT)) == ["bad"]
    [status] = read_run_status(ch_client, dfe_db, [HUNT], now=FIRE).values()
    assert (status.last_run_rows, status.error) == (1, "")

    worker.run(batch_spec([batch_rule("a", dfe_db)]), FIRE + INTERVAL)
    assert read_missed_rules(ch_client, dfe_db, HUNT) == {}
    assert shown("bad")[1] == (HUNT, FIRE, "failed", 0)
    assert [seen.value for seen in metrics.observed("hunt_rules_missed")] == [1, 0]


def test_a_miss_that_cannot_be_recorded_holds_the_window(
    ch_client, hunt_client, dfe_db, coord, monkeypatch
):
    def refused(*_args, **_kwargs):
        raise DatabaseError("Code: 285. TOO_FEW_LIVE_REPLICAS")

    _land(ch_client, dfe_db, ["a"])
    spec = batch_spec([batch_rule("a", dfe_db), batch_rule("bad", dfe_db, column=DROPPED)])
    notifier = Mock()
    notifier.compose.return_value = None
    with monkeypatch.context() as short, pytest.raises(DatabaseError):
        short.setattr(coord, "record_misses", refused)
        HuntWorker(hunt_client, coord, notifier=notifier).run(spec, FIRE)

    assert coord.get_watermark(HUNT) is None
    HuntWorker(hunt_client, coord, notifier=notifier).run(spec, FIRE)
    # The first try stored the detection and told nobody.
    notifier.compose.assert_called_once()
    assert notifier.compose.call_args.args[:3] == (spec, 1, {"a": 1})


class _Stopped(BaseException):
    """Ends a try where a killed process would."""


class _Unanswered:
    """A client that loses the answer to each write of detections."""

    def __init__(self, client) -> None:
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    def command(self, sql, **kwargs):
        self._client.command(sql, **kwargs)
        raise ConnectionResetError("the answer was lost")


def _by_itself(db: str) -> HuntStatement:
    """A hand-written rule for the events of kind ``a``."""
    return HuntStatement(
        sql=(
            f"INSERT INTO `{db}`.detection (_timestamp, _timestamp_load, _org_id, matched_uuid, "
            "rule_id, rule_name, source_table, hunt_name, severity, rule_author, rule_tags, _json) "
            "SELECT _timestamp, _timestamp_load, _org_id, _uuid, 'solo', 'solo', 'main', "
            f"'{HUNT}', 'high', '', [], _json FROM `{db}`.main "
            "WHERE _json.kind::String = 'a' AND {window} AND {unseen}"
        ),
        rule_id="solo",
        source=(db, "main"),
        target=(db, "detection"),
        tenant_ids=("acme",),
    )


@pytest.mark.parametrize(
    ("solo", "cap", "late", "tries", "want"),
    [
        pytest.param(False, 9, False, ["fails"], [5], id="failed_once"),
        pytest.param(False, 3, False, ["fails", "fails"], [4], id="failed_twice_over_its_cap"),
        pytest.param(False, 9, False, ["stops"], [5], id="stopped"),
        pytest.param(False, 9, False, ["stops", "fails"], [5], id="stopped_then_failed"),
        pytest.param(False, 9, True, ["stops"], [5], id="stopped_with_late_events"),
        pytest.param(True, 9, False, ["stops"], [5], id="by_itself_stopped"),
        pytest.param(True, 9, True, ["stops"], [5], id="by_itself_stopped_with_late_events"),
        pytest.param(True, 9, False, ["unanswered"], [5], id="by_itself_unanswered"),
    ],
)
def test_each_stored_match_is_alerted_once_however_many_tries_its_fire_takes(
    ch_client, hunt_client, dfe_db, solo, cap, late, tries, want
):
    faults = {"fails": DatabaseError("Code: 285. TOO_FEW_LIVE_REPLICAS"), "stops": _Stopped()}
    _land(ch_client, dfe_db, ["a"] * 5, at=FIRE - (INTERVAL + 30 if late else 60))
    ChCoordinator(ch_client, database=dfe_db).set_watermark(HUNT, FIRE - INTERVAL)

    def tick(number: int, name: str = "") -> None:
        # Each try is another runner's, which has only ClickHouse to know the last one by.
        at = FIRE + INTERVAL + number * 1000
        coord = ChCoordinator(
            LabClock(ch_client, lambda: at),
            database=dfe_db,
            worker_id=f"w{number}",
            clock=lambda: at,
            sleep=lambda _s: None,
            monotonic=lambda: 0.0,
        )
        if fault := faults.get(name):
            # Only a hunt with batches records its misses.
            step = "waiting_alert" if solo else "record_misses"
            setattr(coord, step, Mock(side_effect=fault))
        worker = HuntWorker(
            _Unanswered(hunt_client) if name == "unanswered" else hunt_client,
            coord,
            notifier=MatchNotifier(),
            safe_horizon=False,
            alerts_of=lambda _hunt_id: spec.alerts,
        )
        HuntRunner(coord, worker, {HUNT: spec}).tick(at)

    with Webhook() as hook:
        spec = batch_spec([] if solo else [batch_rule("a", dfe_db)], cap=cap).model_copy(
            update={
                "alerts": {"channels": [hook.url]},
                "queries": [_by_itself(dfe_db)] if solo else [],
                "customers": ["acme"],
                "tenant_ids": ["acme"],
            }
        )
        for number, name in enumerate(tries):
            if name == "stops":
                with pytest.raises(_Stopped):
                    tick(number, name)
            else:
                tick(number, name)
        tick(len(tries))

    reader = ChCoordinator(ch_client, database=dfe_db)
    assert reader.get_watermark(HUNT) == FIRE
    assert reader.get_safe_horizon_mark(HUNT, worker_module.UNTOLD) is None
    assert hook.detected == want


def test_what_a_rules_page_shows_follows_the_last_try_of_a_fire(ch_client, dfe_db, coord):
    window = (FIRE - INTERVAL, FIRE)
    coord.record_misses(HUNT, FIRE, {"tried": "x", "partly": "no ids for bob"}, window)
    coord.record_misses(
        HUNT, FIRE, {"partly": "no ids for bob"}, window, partly=("partly", "tried")
    )
    coord.record_run(HUNT, FIRE, 4)

    def shown(rule: str) -> list[tuple[str, int, bool]]:
        rows, _total = read_rule_executions(ch_client, dfe_db, rule, [HUNT], limit=9, offset=0)
        return [(row.status, row.rows_returned, "no ids for bob" in row.error) for row in rows]

    assert shown("tried") == [("completed", 4, False)]
    assert shown("partly") == [("completed", 4, True)]
    assert list(read_missed_rules(ch_client, dfe_db, HUNT)) == ["partly"]


class Killed(BaseException):
    """The process ends here."""


class Dying:
    """A client whose process is killed once *left* statements have run, or as the next starts."""

    def __init__(self, client, left: int) -> None:
        self._client = client
        self._left = left

    def __getattr__(self, name):
        call = getattr(self._client, name)

        def counted(*args, **kwargs):
            if self._left == 0:
                raise Killed
            self._left -= 1
            return call(*args, **kwargs)

        return counted


def test_a_kill_at_any_step_leaves_each_detection_stored_or_its_miss(
    ch_client, hunt_client, dfe_db, coord
):
    """Each run dies one statement later than the last, until one gets through.

    The watermark is the last statement of a fire, so a kill always leaves the window to be
    read again.
    """
    coord._lease_writes()  # read once, so each step below is one of the fire's own
    rules = [
        batch_rule("a", dfe_db),
        batch_rule("bad", dfe_db, column=DROPPED),
        batch_rule("noisy", dfe_db),
    ]
    spec = batch_spec(rules, cap=2)

    def stored(fire: int, event: UUID, noisy: list[UUID]) -> tuple[int, int, bool, bool]:
        found = _detections(ch_client, dfe_db)
        summaries = found["noisy", "acme", NIL]
        missed = ch_client.query(
            f"SELECT count() FROM `{dfe_db}`.hunt_run WHERE hunt_id = '{HUNT}::bad' "
            f"AND fire = {fire} AND status = 'failed'"
        ).result_rows[0][0]
        return (
            found["a", "acme", event],
            sum(found["noisy", "acme", one] for one in noisy),
            summaries > summed,
            missed > 0,
        )

    everything = (1, 2, True, True)
    summed = 0
    for step in range(100):
        fire = FIRE + step * INTERVAL
        [event] = _land(ch_client, dfe_db, ["a"], at=fire - 60)
        # Out of the next fire's overlap, which would find those the cap left out.
        noisy = _land(ch_client, dfe_db, ["noisy"] * 3, at=fire - 200)
        # One count of statements for both clients, as one process makes them.
        dying = Dying(ch_client, step)
        coordinator = ChCoordinator(dying, database=dfe_db)
        coordinator._lease_settings = coord._lease_writes()
        try:
            HuntWorker(Shared(hunt_client, dying), coordinator).run(spec, fire)
            break
        except Killed:
            assert coord.get_watermark(HUNT) != fire, step
            HuntWorker(hunt_client, coord).run(spec, fire)
        assert stored(fire, event, noisy) == everything, step
        assert coord.get_watermark(HUNT) == fire
        summed = _detections(ch_client, dfe_db)["noisy", "acme", NIL]
    assert 10 < step < 99


class Shared(Dying):
    """A second client counted with the first."""

    def __init__(self, client, other: Dying) -> None:
        self._client = client
        self._other = other

    @property
    def _left(self) -> int:
        return self._other._left

    @_left.setter
    def _left(self, value: int) -> None:
        self._other._left = value
