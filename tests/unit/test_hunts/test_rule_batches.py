#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_rule_batches.py
#  Purpose:      How Sigma rules share statements, and what a failing one costs the rest
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Groups, parts and the queue that cuts up a failing part.

``tests/integration/test_hunt_batches.py`` runs the statements on ClickHouse. Here a part
"runs" by naming the rules that fail.
"""

import json
import math
from dataclasses import replace
from unittest.mock import Mock
from uuid import UUID

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from urllib3.exceptions import ProtocolError

from dfe_engine.hunts import rule_batches
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.rule_batches import (
    BatchRule,
    Calls,
    Found,
    HuntFaultError,
    HuntPausedError,
    Miss,
    Part,
    PartQueue,
    detections,
    failing_seconds,
    fault_message,
    group_rules,
    statement_seconds,
)
from dfe_engine.hunts.runner import HuntFailures
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.sigma.nodes import Constant, Regex, Text
from dfe_engine.sigma.plain_sql import Column

RULE = BatchRule(
    rule_id="r0",
    name="Rule",
    severity="high",
    source=("dfe", "main"),
    target=("dfe", "detection"),
    log_source=Constant(True),
    condition=Text("a", ("x",)),
    fields={"a": Column("a")},
    tenant_ids=("acme",),
)
EVENT = UUID("019b5a7e-0000-7000-8000-000000000001")


def _rules(count: int) -> list[BatchRule]:
    return [replace(RULE, rule_id=f"r{n}", condition=Text("a", (f"x{n}",))) for n in range(count)]


def _groups(rules):
    return group_rules(rules, hunt_id="h", cap=5, timestamp_field="_timestamp_load")


def _spec(rules) -> HuntSpec:
    return HuntSpec(hunt_id="h", interval_seconds=300, batches=_groups(rules))


def _parts(count: int) -> list[Part]:
    [group] = _groups(_rules(count))
    parts, refused = group.parts(group.rules)
    assert refused == {}
    return parts


@pytest.mark.parametrize(
    ("other", "shared"),
    [
        pytest.param(replace(RULE, rule_id="r1"), True, id="alike"),
        pytest.param(
            replace(RULE, rule_id="r1", fields={"b": Column("b")}), True, id="another-field"
        ),
        pytest.param(replace(RULE, rule_id="r1", source=("dfe", "x")), False, id="source"),
        pytest.param(replace(RULE, rule_id="r1", target=("dfe", "x")), False, id="target"),
        pytest.param(
            replace(RULE, rule_id="r1", log_source=Text("a", ("s",))), False, id="log-source"
        ),
        pytest.param(
            replace(RULE, rule_id="r1", fields={"a": Column("moved")}), False, id="field-moved"
        ),
        pytest.param(replace(RULE, rule_id="r1", tenant_ids=("x",)), False, id="orgs"),
        pytest.param(replace(RULE, rule_id="r1", held=frozenset({"acme"})), True, id="held"),
        pytest.param(RULE, False, id="named-twice"),
    ],
)
def test_rules_share_a_group_only_where_one_read_answers_both(other, shared):
    groups = _groups([RULE, other])

    assert len(groups) == (1 if shared else 2)
    assert [rule for group in groups for rule in group.rules.values()] == [RULE, other]


def test_a_rule_that_can_never_run_is_named_and_the_rest_are_written():
    rules = [*_rules(3), replace(RULE, rule_id="bad", condition=Regex("a", "("))]
    [group] = _groups(rules)

    parts, refused = group.parts(group.rules)

    assert [part.rule_ids for part in parts] == [("r0", "r1", "r2")]
    assert list(refused) == ["bad"]


def test_a_group_too_long_for_one_statement_is_cut(monkeypatch):
    most = len(_parts(40)[0].sql) * 3 // 4
    monkeypatch.setattr(rule_batches, "STATEMENT_BYTES", most)

    parts = _parts(40)

    assert len(parts) > 1
    assert max(len(part.sql) for part in parts) <= most
    assert sorted(r for part in parts for r in part.rule_ids) == sorted(f"r{n}" for n in range(40))


def test_nothing_filters_a_read_after_the_rules_are_worked_out():
    """ClickHouse plans such a filter through every rule's tests, 0.1 s a rule."""
    [group] = _groups([replace(rule, held=frozenset({"acme"})) for rule in _rules(3)])
    [part] = group.parts(group.rules)[0]

    after = part.sql[part.sql.rindex(") GROUP BY rule, _org_id, _uuid") :]
    assert after == (
        ") GROUP BY rule, _org_id, _uuid) GROUP BY rule, _org_id HAVING countIf(kept) > 0 "
        "OR countIf(stored AND at.1 >= {dfe_new:Int64} * 1000) > 0"
    )


def test_the_orgs_a_rule_leaves_out_are_one_literal_of_its_read():
    orgs = tuple(f"org{n:04}" for n in range(2000))
    rules = [
        replace(rule, tenant_ids=orgs, held=frozenset(orgs[1:] if number == 1 else ()))
        for number, rule in enumerate(_rules(3))
    ]
    [group], [bare] = _groups(rules), _groups([replace(rule, held=frozenset()) for rule in rules])
    [part], [other] = group.parts(group.rules)[0], bare.parts(bare.rules)[0]

    assert '[2,"org0001"]' in part.sql
    assert part.sql.count("org0001") == other.sql.count("org0001") + 1


def test_ids_too_long_for_one_statement_make_more_parts(monkeypatch):
    monkeypatch.setattr(rule_batches, "STATEMENT_BYTES", 20_000)
    [group] = _groups([replace(rule, rule_id=rule.rule_id + "x" * 200) for rule in _rules(100)])

    parts, refused = group.parts(group.rules)

    assert refused == {}
    assert [r for part in parts for r in part.rule_ids] == list(group.rules)
    assert max(len(part.sql) for part in parts) <= 20_000


OWN_FAULT = "Code: 427. DB::Exception: cannot compile the pattern"
OWN_TIME = "Code: 159. DB::Exception: Timeout exceeded"
OWN_MEMORY = "Code: 241. DB::Exception: Query memory limit exceeded: would use 5.00 GiB"


class Fire:
    """Runs parts, failing each that holds a bad rule or too many, and keeps what ran.

    Every try takes a minute.
    """

    def __init__(
        self,
        bad=(),
        *,
        says=OWN_FAULT,
        once=(),
        down=False,
        proof=True,
        events=None,
        most=math.inf,
    ):
        self.most = most
        self.bad, self.once, self.says, self.down = set(bad), set(once), says, down
        self.proof = proof
        self.now = 0.0
        self.events, self.counts = events or {}, 0
        self.calls = Calls(self.run, self.read, self.probe, self.by_org)
        self.tried: list[tuple[str, ...]] = []
        self.ran: list[str] = []

    def queue(self, parts, *, patience: float = 1e9, **back) -> PartQueue:
        """Run *parts* and return their queue, which is kept if the fire stops."""
        self.last = PartQueue(parts, patience=patience, clock=lambda: self.now, **back)
        self.last.work(self.calls)
        return self.last

    def run(self, part: Part) -> dict[str, Miss]:
        self.now += 60
        self.tried.append(part.rule_ids)
        if len(part.rule_ids) > self.most:
            raise DatabaseError(OWN_TIME)
        if failing := (self.bad | self.once) & set(part.rule_ids):
            if len(part.rule_ids) == 1:
                self.once -= failing
            raise self.says if isinstance(self.says, Exception) else DatabaseError(self.says)
        self.ran += part.rule_ids
        return {}

    def read(self, part: Part) -> None:
        if not self.proof:
            raise DatabaseError(self.says)

    def by_org(self, part: Part) -> dict[str, int]:
        self.counts += 1
        return self.events

    def probe(self, part: Part) -> None:
        if self.down:
            raise DatabaseError("Code: 60. DB::Exception: Unknown table dfe.main")


@pytest.mark.parametrize(
    ("bad", "says", "most_tries"),
    [
        pytest.param([], OWN_FAULT, 1, id="none"),
        # A cut costs eight tries, or one for each rule.
        pytest.param([3], OWN_FAULT, 1 + 8 + 2, id="one"),
        pytest.param([3], ValueError("not the driver's"), 1 + 8 + 2, id="one-of-pythons"),
        pytest.param([0, 15], OWN_FAULT, 1 + 8 + 2 * 2, id="two"),
        pytest.param(range(8), OWN_FAULT, 1 + 8 + 2 * 4, id="half"),
        pytest.param(range(16), OWN_FAULT, 1 + 8 + 2 * 8, id="every-one"),
        # A rule past its own limit is tried again after another part.
        pytest.param([3], OWN_TIME, 1 + 8 + 2 + 1, id="one-too-slow"),
        pytest.param(range(8), OWN_MEMORY, 1 + 8 + 2 * 4 + 8, id="half-too-big"),
    ],
)
def test_only_the_rules_at_fault_miss(bad, says, most_tries):
    missing = {f"r{n}" for n in bad}
    fire = Fire(missing, says=says)

    queue = fire.queue(_parts(16))

    assert set(queue.missed) == missing
    assert sorted(fire.ran) == sorted({f"r{n}" for n in range(16)} - missing)
    assert len(fire.tried) <= most_tries
    assert sorted(r for part in queue.parts for r in part.rule_ids) == sorted(
        f"r{n}" for n in range(16)
    )


@pytest.mark.parametrize(
    "says",
    [
        "Code: 241. DB::Exception: User memory limit exceeded: would use 5.00 GiB",
        "Code: 241. DB::Exception: (total) memory limit exceeded: would use 5.00 GiB",
        "Code: 243. DB::Exception: Cannot reserve 1.00 MiB, not enough space",
        "Code: 202. DB::Exception: Too many simultaneous queries",
        "Code: 201. DB::Exception: Quota has been exceeded",
        "Code: 210. DB::Exception: Connection refused",
        "Code: 99999. DB::Exception: an error nobody has listed",
        OSError("the network"),
        ProtocolError("the answer broke off"),
    ],
    ids=str,
)
@pytest.mark.parametrize("bad", [["r0"], ["r0", "r1", "r2", "r3"]], ids=["one", "all"])
def test_a_shortage_of_the_servers_holds_the_fire_and_no_rule_misses(says, bad):
    for parts in (_parts(4), _alone(_rules(4))[::-1]):
        fire = Fire(bad, says=says)

        with pytest.raises(HuntFaultError, match="can't run the hunt now"):
            fire.queue(parts)

        assert fire.last.missed == {}


@pytest.mark.parametrize("says", [OWN_TIME, OWN_MEMORY])
@pytest.mark.parametrize(
    ("bad", "proof"),
    [
        pytest.param(["r0", "r1"], True, id="no-other-rule-ran"),
        pytest.param(["r0"], False, id="the-other-rule-fails-now"),
    ],
)
def test_a_limit_every_read_passes_is_no_rules_fault(says, bad, proof):
    fire = Fire(bad, says=says, proof=proof)

    with pytest.raises(HuntFaultError, match="can't run the hunt now"):
        fire.queue(_parts(2))

    assert fire.last.missed == {}


def test_the_healthy_pieces_run_before_the_bad_one_is_cut_again():
    fire = Fire({"r0"})

    fire.queue(_parts(16))

    pairs = [(f"r{n}", f"r{n + 1}") for n in range(0, 16, 2)]
    assert fire.tried[1:] == [*pairs, ("r0",), ("r1",)]


def test_a_rule_that_works_the_second_time_has_not_missed():
    fire = Fire(once={"r1"}, says=OWN_TIME)

    assert fire.queue(_parts(2)).missed == {}
    assert sorted(fire.ran) == ["r0", "r1"]


def test_tables_that_cannot_be_read_fail_the_fire_with_no_part_cut():
    fire = Fire({"r0"}, down=True)

    with pytest.raises(HuntFaultError, match="can't be read"):
        fire.queue(_parts(2))

    assert fire.tried == [("r0", "r1")]
    assert [part.rule_ids for part in fire.last.parts] == [("r0", "r1")]


def test_a_miss_says_no_more_than_the_kind_of_an_error_of_pythons():
    queue = Fire({"r0"}, says=ValueError("a value of a row")).queue(_parts(2))

    assert queue.missed == {"r0": "the runner failed with ValueError; its log has the reason"}


def test_a_fault_of_the_hunts_ends_the_fire_and_no_rule_misses():
    fire = Fire({"r0"}, says=HuntFaultError("the replica may be behind"))

    with pytest.raises(HuntFaultError, match="may be behind"):
        fire.queue(_parts(2))

    assert (fire.tried, fire.last.missed) == ([("r0", "r1")], {})


def test_a_rule_whose_detections_are_refused_misses():
    queue = PartQueue(_parts(2), patience=300)

    queue.work(Calls(lambda _part: {"r0": Miss("too long")}, Mock(), Mock(), Mock()))

    assert (queue.missed, len(queue.ended), queue.settled) == ({"r0": "too long"}, 1, True)


def test_a_fire_stops_once_its_failing_tries_run_out_of_time():
    fire = Fire({f"r{n}" for n in range(8)})

    with pytest.raises(HuntPausedError, match="carries on from here"):
        fire.queue(_parts(8), patience=300)

    assert len(fire.tried) == 5


def test_a_fire_that_cut_nothing_has_got_no_nearer_the_rules_at_fault():
    fire = Fire({f"r{n}" for n in range(8)}, says=OWN_TIME)

    with pytest.raises(HuntFaultError, match="carries on from here") as stopped:
        fire.queue(_alone(_rules(8)), patience=300)

    assert not isinstance(stopped.value, HuntPausedError)
    assert sorted(r for part in fire.last.parts for r in part.rule_ids) == [
        f"r{n}" for n in range(8)
    ]


def test_tries_that_work_take_none_of_that_time():
    parts = _alone(_rules(20))
    fire = Fire({"r0"})

    assert set(fire.queue(parts, patience=180).missed) == {"r0"}
    assert len(fire.ran) == 19


def _alone(rules) -> list[Part]:
    return [part for rule in rules for part in _groups([rule])[0].parts([rule.rule_id])[0]]


@pytest.mark.parametrize(
    ("bad", "allowance", "tried", "missed"),
    [
        # Each try takes a minute.
        pytest.param({"r1", "r2", "r3"}, 60, ["r1"], ["r1"], id="one-uses-it-up"),
        pytest.param({"r1", "r2", "r3"}, 61, ["r1", "r2"], ["r1", "r2"], id="two-share-it"),
        pytest.param({"r2"}, 180, ["r1", "r2", "r3"], ["r2"], id="one-that-works-is-back"),
    ],
)
def test_rules_back_from_a_rest_get_one_try_and_share_a_time(bad, allowance, tried, missed):
    fresh, *back = _alone(_rules(4))
    fire = Fire(bad, says=OWN_TIME)

    queue = fire.queue([fresh], patience=60, back=back, allowance=allowance)

    assert fire.tried == [("r0",), *((rule,) for rule in tried)]
    assert list(queue.missed) == missed
    assert [part.rule_ids[0] for part in queue.waiting] == [
        rule for rule in ("r1", "r2", "r3") if rule not in tried
    ]
    assert queue.settled is (tried != missed)
    assert len(queue.parts) == 4


def test_with_no_other_rule_every_one_back_from_a_rest_may_prove_the_server_well():
    fire = Fire({"r0", "r1"}, says=OWN_TIME)

    queue = fire.queue([], back=_alone(_rules(3)), allowance=60)

    assert (list(queue.missed), fire.ran) == ([], ["r2"])
    assert [part.rule_ids for part in queue.waiting] == [("r0",), ("r1",)]


def test_the_rule_that_rested_longest_is_tried_first():
    runs = Runs(4, set())
    for rule, fire in (("r1", 600), ("r2", 300), ("r3", 0)):
        for at in (fire, fire + 300):
            runs.failures.rule_ran("h", _rules(4)[int(rule[1])], at, 300, "too slow")

    turn = runs.worker._parts_of(runs.spec, 1200)

    assert [part.rule_ids for part in turn.parts] == [("r0",)]
    assert [part.rule_ids for part in turn.back] == [("r3",), ("r2",)]
    assert [part.rule_ids for part in turn.idle] == [("r1",)]
    assert set(turn.reasons.values()) == {"not tried again yet after: too slow"}


@pytest.mark.parametrize(
    ("interval", "seconds"), [(60, 300), (300, 300), (1800, 1800), (3600, 3600), (604800, 3600)]
)
def test_a_fire_may_fail_for_an_interval_from_five_minutes_to_an_hour(interval, seconds):
    assert failing_seconds(interval) == seconds


class Runs:
    """One hunt's fires, each stopped after five minutes of failing tries."""

    def __init__(self, count: int, bad, most=math.inf) -> None:
        self.most = most
        self.failures = HuntFailures()
        self.worker = HuntWorker(Mock(), Mock(), failures=self.failures)
        self.spec = HuntSpec(hunt_id="h", interval_seconds=300, batches=_groups(_rules(count)))
        self.bad = bad

    def fire(self, at: int) -> tuple[Fire, set[str]] | None:
        """Run the fire, returning its tries and the rules left out, or None if it stopped."""
        fire = Fire(self.bad, most=self.most)
        turn = self.worker._parts_of(self.spec, at)
        try:
            fire.queue(
                turn.parts,
                patience=300,
                back=turn.back,
                allowance=60,
                apart=turn.apart,
                apart_allowance=60,
            )
        except HuntFaultError:
            return None
        finally:
            turn.kept.parts = fire.last.parts + turn.idle
            turn.kept.cut += fire.last.cut
            self.worker._note_tries(self.spec, at, fire.last)
        idle = [part for part in turn.idle + fire.last.waiting if not part.apart]
        left_out = {part.rule_ids[0] for part in idle}
        assert left_out <= turn.reasons.keys()
        left_out |= fire.last.missed.keys()
        self.worker._join_after(turn.kept, self.spec, at, left_out, settled=fire.last.settled)
        return fire, left_out

    def until_done(self, at: int) -> tuple[Fire, set[str]]:
        """Run the fire again and again, as the runner does while its window is held."""
        return next(done for _ in range(50) if (done := self.fire(at)))


def test_a_hunt_whose_every_rule_fails_gets_through_its_window_in_the_end():
    everyone = {f"r{n}" for n in range(8)}
    runs = Runs(8, everyone)

    # At the third, every rule rests from the second, so all of them are tried again.
    for at in (0, 300, 600):
        assert runs.until_done(at)[1] == everyone


def test_the_parts_are_whole_again_the_fire_after_a_rule_recovers():
    runs = Runs(8, {"r0", "r5"})
    runs.until_done(0)
    runs.bad = {"r0"}

    done = {at: runs.fire(at) for at in range(300, 9600, 300)}
    tried = {at: fire[0].tried for at, fire in done.items() if fire}

    # The other rule ran again at 600, and the one still at fault is by itself in them.
    failed = [at for at, parts in tried.items() if ("r0",) in parts]
    whole = [
        at for at, parts in tried.items() if ("r1", "r2", "r3", "r4", "r5", "r6", "r7") in parts
    ]
    assert (failed, whole[0]) == ([300, 900, 2100, 4500, 9300], 900)


def test_rules_too_slow_together_stay_cut_for_an_hour():
    runs = Runs(16, {"r3"}, most=2)
    runs.until_done(0)
    runs.bad = set()

    tried = {at: runs.until_done(at)[0].tried for at in range(300, 7800, 300)}

    # The first cut had a rule at fault to blame, and the second had none.
    assert [at for at, parts in tried.items() if any(len(part) > 2 for part in parts)] == [
        300,
        3900,
        7500,
    ]


def test_a_rule_of_two_sources_rests_on_the_one_it_missed_alone():
    other = replace(RULE, source=("dfe", "other"))
    runs = Runs(0, set())
    runs.spec = runs.spec.model_copy(update={"batches": _groups([RULE, other])})
    for at in (0, 300):
        parts = runs.worker._parts_of(runs.spec, at).kept.parts
        fire = Fire()
        fire.last = PartQueue(parts, patience=300)
        fire.last.work(
            replace(
                fire.calls,
                run=lambda part: (
                    {"r0": Miss("too heavy")} if part.group.source == RULE.source else {}
                ),
            )
        )
        runs.worker._note_tries(runs.spec, at, fire.last)

    [idle] = runs.worker._parts_of(runs.spec, 600).idle
    assert idle.group.source == RULE.source


def _fires_left_out(failures: HuntFailures, interval: int, misses: int) -> list[int]:
    """Fail a rule *misses* times, and return how many fires it rested for after each."""
    rests, fire = [], 0
    for _ in range(misses):
        failures.rule_ran("h", RULE, fire, interval, "too heavy")
        tried = fire + interval
        while (rest := failures.rule_rest("h", RULE)) and rest.covers(tried):
            tried += interval
        rests.append((tried - fire) // interval - 1)
        fire = tried
    return rests


@pytest.mark.parametrize(
    ("interval", "rests"),
    [
        (300, [0, 1, 3, 7, 15, 31, 63, 127, 255, 287, 287]),
        (3600, [0, 1, 3, 7, 15, 23, 23]),
        (86400, [0, 0, 0]),
        (604800, [0, 0, 0]),
    ],
)
def test_a_rule_rests_longer_after_each_miss_up_to_a_day(interval, rests):
    assert _fires_left_out(HuntFailures(), interval, len(rests)) == rests


@pytest.mark.parametrize(
    ("clears", "rests"),
    [
        pytest.param(lambda f: None, True, id="nothing"),
        pytest.param(lambda f: f.rule_ran("h", RULE, 600, 300, None), False, id="it-ran"),
        pytest.param(lambda f: f.retain({"h": _spec([RULE])}), True, id="its-hunt-reloaded"),
        pytest.param(lambda f: f.retain({"other": _spec([RULE])}), False, id="its-hunt-gone"),
        pytest.param(lambda f: f.retain({"h": _spec(_rules(0))}), False, id="its-hunt-lost-it"),
    ],
)
def test_a_rest_ends_when_the_rule_runs_or_its_hunt_goes(clears, rests):
    failures = HuntFailures()
    for fire in (0, 300):
        failures.rule_ran("h", RULE, fire, 300, "too heavy")

    clears(failures)

    assert (failures.rule_rest("h", RULE) is not None) is rests
    edited = replace(RULE, condition=Text("a", ("y",)))
    assert failures.rule_rest("h", edited) is None


def test_a_try_for_every_org_ends_the_rests_for_some_of_them():
    failures = HuntFailures()
    failures.rule_ran("h", RULE, 0, 300, "too heavy", ("a", "b"))
    failures.rule_ran("other", RULE, 0, 300, "too heavy", ("a", "b"))

    failures.rule_ran("h", RULE, 300, 300, None)

    assert failures.rule_rest("h", RULE, ("a", "b")) is None
    assert failures.rule_rest("other", RULE, ("a", "b")) is not None


@pytest.mark.parametrize(
    ("interval", "covered", "seconds"),
    [(300, 300, 60), (300, 420, 120), (3600, 3600, 720), (3600, 9000, 1800), (60, 60, 60)],
)
def test_a_statement_gets_longer_for_a_longer_window(interval, covered, seconds):
    assert statement_seconds(interval, 0, covered) == seconds


def test_a_detection_is_sent_as_one_row_that_no_text_can_break():
    rule = replace(RULE, name='a "quoted"\nname', author="Someone", tags=("attack.t1003",))

    [(count, listed)] = detections([(Found(rule, "acme", 1), (17, 16, EVENT))])
    sent = listed.files[0].data

    row = ["r0", rule.name, "high", "Someone", ["attack.t1003"], "acme", str(EVENT), 17, 16]
    assert (count, [json.loads(line) for line in sent.splitlines()]) == (1, [row])


@pytest.mark.parametrize(
    ("lines", "size", "counts"),
    [
        pytest.param(4, 10**6, [4, 1], id="by-lines"),
        pytest.param(10, 270, [3, 2], id="by-bytes"),
        pytest.param(10, 1, [1] * 5, id="one-over-the-bound"),
    ],
)
def test_a_write_is_bounded_by_lines_and_by_bytes(monkeypatch, lines, size, counts):
    monkeypatch.setattr(rule_batches, "CHUNK_DETECTIONS", lines)
    monkeypatch.setattr(rule_batches, "CHUNK_BYTES", size)
    found = Found(RULE, "acme", 5)

    sent = list(detections((found, (n, n, EVENT)) for n in range(5)))

    assert [count for count, _listed in sent] == counts
    lists = [listed.files[0].data.splitlines() for _count, listed in sent]
    assert [len(each) for each in lists] == counts
    assert [json.loads(line)[-1] for each in lists for line in each] == list(range(5))


ORGS = ("acme", "big", "bob")


class Flood(Fire):
    """Fails each part that reads for one org, for want of time."""

    def run(self, part: Part) -> dict[str, Miss]:
        self.now += 60
        self.tried.append((*part.rule_ids, *part.orgs))
        if "big" in (part.orgs or ORGS) or self.bad & set(part.rule_ids):
            raise DatabaseError(f"{OWN_TIME}: while executing equals(_org_id, 'big')")
        self.ran += part.rule_ids
        return {}


def _shared(count: int, **fields) -> list[BatchRule]:
    return [replace(rule, tenant_ids=ORGS, **fields) for rule in _rules(count)]


@pytest.mark.parametrize("patience", [120, 1e9], ids=["out-of-time", "every-rule-tried"])
def test_an_org_that_holds_up_every_rule_misses_by_itself(patience):
    [group] = _groups(_shared(4))
    fire = Flood(events={"acme": 5, "big": 90, "bob": 5})

    queue = fire.queue(group.parts(group.rules)[0], patience=patience, apart_allowance=60)

    assert fire.counts == 1
    assert sorted(fire.ran) == ["r0", "r1", "r2", "r3"]
    assert set(queue.missed) == queue.partly == {"r0", "r1", "r2", "r3"}
    assert all(why.startswith("for 1 of its 3 orgs: ") for why in queue.missed.values())
    assert "big" not in " ".join(queue.missed.values())
    # What wasn't reached is first of those the next fire starts with.
    assert [part.apart for part in queue.parts] == [True] * 4 + [False]
    assert queue.apart_seconds == 60


@pytest.mark.parametrize(
    ("orgs", "events"),
    [
        pytest.param(ORGS, {"acme": 5, "big": 10, "bob": 5}, id="no-org-is-most"),
        pytest.param(ORGS, {}, id="none-counted"),
        pytest.param(("big",), {"big": 9}, id="one-org"),
    ],
)
def test_with_no_org_to_set_apart_the_fire_ends(orgs, events):
    [group] = _groups([replace(rule, tenant_ids=orgs) for rule in _rules(2)])
    fire = Flood(events=events)

    with pytest.raises(HuntFaultError, match="can't run the hunt now"):
        fire.queue(group.parts(group.rules)[0])

    assert (fire.last.missed, fire.counts) == ({}, len(orgs) > 1)


def test_a_miss_for_one_org_doesnt_quote_the_read_that_names_it():
    [group] = _groups(_shared(1))
    fire = Flood()

    queue = fire.queue([], apart=group.parts(["r0"], ("big",), apart=True)[0], apart_allowance=60)

    assert queue.missed == {
        "r0": "for 1 of its 3 orgs: ClickHouse stopped with code 159; the log has the reason"
    }


def test_an_org_set_apart_has_a_fifth_of_the_time_and_rests_no_rule():
    runs = Runs(0, set())
    runs.spec = runs.spec.model_copy(update={"batches": _groups(_shared(2))})
    [group] = runs.spec.batches
    turn = runs.worker._parts_of(runs.spec, 0)
    turn.kept.parts = [
        *group.parts(group.rules, ("acme", "bob"))[0],
        *group.parts(group.rules, ("big",), apart=True)[0],
    ]

    turn = runs.worker._parts_of(runs.spec, 300)
    fire = Flood()
    fire.queue(turn.parts, apart=turn.apart, apart_allowance=60)
    runs.worker._note_tries(runs.spec, 300, fire.last)

    assert [part.orgs for part in turn.apart] == [("big",)]
    assert fire.last.partly == {"r0", "r1"}
    assert not any(runs.failures.rule_rest("h", rule, ("big",)) for rule in group.rules.values())


@pytest.mark.parametrize("bad", [set(), {"r1"}], ids=["works", "misses-again"])
def test_a_rule_back_from_a_rest_is_tried_without_the_org_set_apart(bad):
    runs = Runs(0, set())
    runs.spec = runs.spec.model_copy(update={"batches": _groups(_shared(2))})
    [group] = runs.spec.batches
    turn = runs.worker._parts_of(runs.spec, 0)
    turn.kept.parts = [
        *group.parts(["r0"], ("acme", "bob"))[0],
        *group.parts(["r1"])[0],
        *group.parts(["r0"], ("big",), apart=True)[0],
    ]
    for at in (0, 300):
        runs.failures.rule_ran("h", group.rules["r1"], at, 300, "too slow")

    turn = runs.worker._parts_of(runs.spec, 900)
    fire = Flood(bad)
    fire.queue(turn.parts, back=turn.back, allowance=60, apart=turn.apart, apart_allowance=61)
    runs.worker._note_tries(runs.spec, 900, fire.last)

    assert fire.tried == [
        ("r0", "acme", "bob"),
        ("r1", "acme", "bob"),
        ("r0", "big"),
        ("r1", "big"),
    ]
    assert fire.last.partly == {"r0", "r1"} - bad
    # The rest is the rule's own, so its parts written whole again still leave it out.
    rest = runs.failures.rule_rest("h", group.rules["r1"])
    assert (rest and rest.wait) == (1200 if bad else None)


def test_a_rule_held_for_the_org_set_apart_has_no_part_of_it():
    rules = _shared(2)
    rules[1] = replace(rules[1], held=frozenset({"big"}))
    [group] = _groups(rules)

    [part] = group.parts(group.rules, ("big",), apart=True)[0]

    assert part.rule_ids == ("r0",)
    assert "acme" not in part.sql


@pytest.mark.parametrize("smallest", [1, 2])
def test_a_rule_that_finds_too_much_is_read_for_fewer_orgs(smallest):
    orgs = tuple(f"o{n}" for n in range(8))
    [group] = _groups([replace(RULE, tenant_ids=orgs)])
    ran: list[str] = []

    def run(part: Part) -> dict[str, Miss]:
        if len(part.orgs or orgs) > smallest:
            raise DatabaseError("Code: 396. DB::Exception: Limit for result exceeded")
        ran.extend(part.orgs)
        return {}

    queue = PartQueue(group.parts(group.rules)[0], patience=1e9)
    queue.work(Calls(run, Mock(), Mock(), Mock()))

    assert (sorted(ran), queue.missed) == (sorted(orgs), {})


def test_a_rule_that_fails_for_one_org_of_its_split_rests_there_alone():
    failures = HuntFailures()
    failures.rule_ran("h", RULE, 0, 300, "too slow", ("o1",))

    assert failures.rule_rest("h", RULE, ("o1",)) is not None
    assert failures.rule_rest("h", RULE) is None
    assert failures.rule_rest("h", RULE, ("o2",)) is None


@pytest.mark.parametrize(
    ("column", "clock"),
    [("_timestamp_load", "at.1"), ("_timestamp", "at.2"), ("seen", "at.3")],
)
def test_what_an_earlier_fire_stored_is_told_by_the_hunts_own_time(column, clock):
    [group] = group_rules([RULE], hunt_id="h", cap=5, timestamp_field=column)

    [part] = group.parts(group.rules)[0]

    assert f"countIf(stored AND {clock} >= {{dfe_new:Int64}} * 1000)" in part.sql
    assert ("seen" in part.sql) is (column == "seen")


@pytest.mark.parametrize(
    ("refused", "reason", "rests"),
    [
        pytest.param({"big"}, "for 1 of its 3 orgs: too heavy", False, id="one-org"),
        pytest.param(set(ORGS), "too heavy", True, id="every-org"),
    ],
)
def test_a_rule_rests_only_where_no_orgs_detections_were_stored(refused, reason, rests):
    runs = Runs(0, set())
    runs.spec = runs.spec.model_copy(update={"batches": _groups(_shared(2))})
    turn = runs.worker._parts_of(runs.spec, 0)
    queue = PartQueue(turn.parts, patience=300)

    queue.work(
        replace(Fire().calls, run=lambda _part: {"r0": Miss("too heavy", frozenset(refused))})
    )
    runs.worker._note_tries(runs.spec, 0, queue)

    assert (queue.missed, queue.partly) == ({"r0": reason}, set() if rests else {"r0"})
    rule = runs.spec.batches[0].rules["r0"]
    assert (runs.failures.rule_rest("h", rule) is not None) is rests


@pytest.mark.parametrize("first", ["whole", "part"])
def test_a_miss_on_one_source_isnt_hidden_by_a_smaller_one_on_another(first):
    [one], [other] = (_groups([replace(r, source=("dfe", s)) for r in _shared(1)]) for s in "ab")
    whole = one.parts(["r0"])[0]
    part = other.parts(["r0"], ("big",))[0]
    queue = PartQueue([], patience=300)

    for left in (whole, part) if first == "whole" else (part, whole):
        queue.leave(left[0], {"r0": "at rest" if left is whole else "one org"})

    assert (queue.missed, queue.partly) == ({"r0": "at rest"}, set())


def test_the_orgs_of_a_rule_cut_up_for_its_size_stay_cut_for_an_hour():
    runs = Runs(1, set())
    kept = runs.worker._parts_of(runs.spec, 0).kept
    kept.cut = [("r0",)]

    runs.worker._join_after(kept, runs.spec, 0, {"r0"}, settled=True)

    assert kept.join_at == 3600


@pytest.mark.parametrize(
    ("orgs", "want"),
    [
        pytest.param(("acme", "bob"), "code 47; the log has the reason", id="of_two_orgs"),
        pytest.param(("acme",), "IN ('acme')", id="the_one_org"),
        pytest.param(("zed", "bob"), "IN ('acme')", id="neither_is_named"),
    ],
)
def test_a_miss_gives_only_the_code_of_an_error_that_names_one_of_several_orgs(orgs, want):
    error = DatabaseError(
        "Code: 47. DB::Exception: Unknown identifier x in scope SELECT 1 WHERE _org_id "
        "IN ('acme'). (UNKNOWN_IDENTIFIER)"
    )

    assert want in fault_message(error, orgs=orgs)
