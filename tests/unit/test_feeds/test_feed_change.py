#  Project:      dfe-engine
#  File:         tests/unit/test_feeds/test_feed_change.py
#  Purpose:      What the pass makes of its inputs, outputs and counts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tables over the pass's working out: no clock and no database."""

from collections.abc import Callable

import pytest

from dfe_engine.feeds.change import rule_name
from dfe_engine.feeds.models import Feed, FetchRecord, RuleGroup
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.yaml_utils import yaml_dump_string
from tests.support.feed_world import World, item, source

QUIET = {("x", "acme"): 5, ("x", "beta"): 5}
NOISY_BETA = {("x", "acme"): 5, ("x", "beta"): 4210}


def states(change) -> list[tuple[str, str]]:
    return sorted((d.state, d.org) for d in change.decisions)


def test_a_quiet_item_becomes_a_running_rule_and_a_hunt():
    world = World()
    world.matches = QUIET

    change = world.settle()

    name = rule_name("wef", "core", "one")
    assert list(world.rules) == [name]
    assert world.rule()["where_clause"] == "a = 'x'"
    assert world.rule()["origin"]["columns"] == ["a"]
    assert world.entry() == {"rule_name": name, "orgs": ["acme", "beta"]}
    hunt = world.hunts["wef"]
    assert (hunt["cron"], hunt["customers"]) == ("*/15 * * * *", ["acme", "beta"])
    assert hunt["customer_tenant_ids"] == {"acme": ["acme"], "beta": ["beta"]}
    assert change.decisions == []
    assert world.settle().writes is False
    assert world.counted == []


def test_a_noisy_org_is_held_with_its_worst_day():
    world = World()
    world.matches = NOISY_BETA

    change = world.settle()

    assert world.runs() == ["acme"]
    assert world.entry()["held"] == {"beta": {"matches": 4210}}
    assert [(d.state, d.org, d.matches) for d in change.decisions] == [("noisy", "beta", 4210)]


def test_a_limit_lets_a_held_org_run_and_taking_it_back_holds_it_again():
    world = World()
    world.matches = NOISY_BETA
    world.settle()

    world.choose(sources={"wef": {"beta": {"limit": 5000}}})
    world.settle()

    assert world.runs() == ["acme", "beta"]
    assert world.entry()["over"] == {"beta": 4210}
    assert world.counted == []

    world.choices.clear()
    world.settle()

    assert world.entry()["held"] == {"beta": {"matches": 4210}}
    assert "over" not in world.entry()


@pytest.mark.parametrize(
    ("before", "held"),
    [
        pytest.param(QUIET, {"acme": {"stopped": True}}, id="running_org"),
        pytest.param(
            NOISY_BETA,
            {"acme": {"stopped": True}, "beta": {"matches": 4210}},
            id="beside_a_noisy_one",
        ),
    ],
)
def test_a_stop_holds_an_org_and_taking_it_back_tries_it_again(before, held):
    world = World()
    world.matches = before
    world.settle()

    world.choose(sources={"wef": {"acme": {"stop": True}}})
    world.settle()

    assert world.entry()["held"] == held

    world.choices.clear()
    world.settle()

    assert "acme" in world.runs()
    assert world.counted == ["x"]


@pytest.mark.parametrize(
    "off",
    [
        pytest.param(lambda w: w.choose(off=True), id="off"),
        pytest.param(lambda w: w.items["core"].clear(), id="item_gone"),
        pytest.param(lambda w: w.set_item(dropped=True), id="item_retired_upstream"),
        pytest.param(lambda w: w.groups.clear(), id="group_gone"),
        pytest.param(lambda w: w.feeds.clear(), id="feed_gone"),
        pytest.param(lambda w: w.orgs.clear(), id="orgs_gone"),
    ],
)
def test_a_rule_nobody_asks_for_goes_at_once(off):
    world = World()
    world.settle()

    off(world)
    change = world.settle()

    assert world.rules == {}
    assert world.hunts["wef"]["rules"] == []
    assert world.hunts["wef"]["customers"] == []
    assert world.counted == []
    assert change.decisions == []


def test_a_retired_item_runs_while_a_person_has_an_edit_of_it():
    world = World()
    world.set_item(dropped=True)
    world.choose(edit=item(wants="y").body)

    world.settle()

    assert world.rule()["where_clause"] == "a = 'y'"
    assert world.runs() == ["acme", "beta"]

    world.choose(sources={"wef": {"acme": {"limit": 5000}}})
    world.settle()

    assert world.rules == {}


def test_an_org_taken_off_a_group_leaves_the_rest_as_they_were():
    world = World()
    world.matches = NOISY_BETA
    world.settle()

    world.groups["g"] = RuleGroup(feed="core", match={}, orgs=["acme"])
    world.settle()

    assert world.entry() == {"rule_name": rule_name("wef", "core", "one"), "orgs": ["acme"]}
    assert world.counted == []


def test_a_source_removed_takes_its_rules_and_hunt():
    world = World()
    world.sources["okta"] = source(name="okta")
    world.settle()
    assert sorted(world.hunts) == ["okta", "wef"]

    del world.sources["okta"]
    world.settle()

    assert sorted(world.hunts) == ["wef"]
    assert list(world.rules) == [rule_name("wef", "core", "one")]


def test_the_test_world_settles_however_many_sources_it_counts():
    world = World()
    world.sources = {name: source(name=name) for name in (f"s{at}" for at in range(25))}

    world.settle()

    assert len(world.hunts) == 25


def test_an_item_asked_for_with_no_source_to_take_it_is_said_to_wait():
    world = World()
    world.sources = {}

    change = world.settle()

    [decision] = change.decisions
    said = (decision.state, decision.feed, decision.item, decision.source)
    assert said == ("waiting", "core", "one", "")
    assert "no source" in decision.detail


@pytest.mark.parametrize("listed", [False, True], ids=["left_out_of_the_sources", "among_them"])
@pytest.mark.parametrize("runs", [False, True], ids=["no_rule_yet", "rule_runs"])
def test_an_item_whose_only_source_is_blocked_is_not_said_to_have_none(runs: bool, listed: bool):
    world = World()
    if runs:
        world.settle()
    world.blocked = {"wef": "its hunt can't be written"}
    if not listed:
        world.sources = {}

    change = world.settle()

    assert change.decisions == []
    assert bool(world.rules) is runs


def test_an_unedited_rule_says_what_its_body_says():
    world = World()
    world.set_item(title="Body", level="high", author="Us", tags=["attack.t1105"])
    stored = {"title": "Stored", "level": "low", "author": "Them", "tags": ["attack.t1059"]}
    world.items["core"]["one"] = world.items["core"]["one"].model_copy(update=stored)

    world.settle()

    rule = world.rule()
    said = (rule["name"], rule["severity"], rule["origin"]["author"], rule["origin"]["tags"])
    assert said == ("Body", "high", "Us", ["attack.t1105"])


def test_an_org_with_no_events_a_day_old_waits():
    world = World()
    world.sources["wef"] = source(ready="acme")

    change = world.settle()

    assert world.runs() == ["acme"]
    assert world.entry()["orgs"] == ["acme"]
    assert states(change) == [("waiting", "beta")]

    world.sources["wef"] = source()
    world.settle()

    assert world.runs() == ["acme", "beta"]


def test_no_trial_days_turns_everything_on_at_once():
    world = World()
    world.feeds["core"] = Feed(type="made-up", from_="git", location="x", trial={"days": 0})
    world.sources["wef"] = source(ready="")
    world.matches = NOISY_BETA

    world.settle()

    assert world.runs() == ["acme", "beta"]
    assert world.counted == []


@pytest.mark.parametrize(
    ("wants", "newer"),
    [
        pytest.param("x", None, id="held_on_its_count"),
        pytest.param("boom", None, id="held_uncounted"),
        pytest.param("x", "y", id="newer_version_waiting"),
        pytest.param("x", "boom", id="newer_version_uncounted"),
    ],
)
def test_turning_trials_off_releases_what_a_trial_held(wants: str, newer: str | None):
    world = World()
    world.set_item(wants=wants)
    world.matches = NOISY_BETA | {("y", "acme"): 500}
    world.settle()
    if newer:
        world.set_item(wants=newer)
        world.settle()

    world.feeds["core"] = Feed(type="made-up", from_="git", location="x", trial={"days": 0})
    change = world.settle()

    assert world.runs() == ["acme", "beta"]
    assert "held" not in world.entry()
    assert "next" not in world.rule()
    assert world.rule()["where_clause"] == f"a = '{newer or wants}'"
    assert change.decisions == []


def test_a_failed_count_is_tried_again_the_next_day():
    world = World()
    world.set_item(wants="boom")

    change = world.settle()

    assert world.runs() == []
    assert states(change) == [("unmeasured", "acme"), ("unmeasured", "beta")]
    world.settle()
    assert world.counted == []

    world.today = "2026-12-02"
    world.settle()

    assert world.counted == ["boom"]


@pytest.mark.parametrize(
    ("item", "state", "says"),
    [
        pytest.param({"reads": "z"}, "waiting", "no column z", id="missing_column"),
        pytest.param({"reject": "not a rule"}, "rejected", "not a rule", id="rejected"),
        pytest.param({"edit": "[not: yaml"}, "rejected", "can't read it", id="bad_edit"),
    ],
)
def test_an_item_no_source_binds_makes_no_rule(item, state, says):
    world = World()
    if edit := item.pop("edit", None):
        world.choose(edit=edit)
    world.set_item(**item)

    change = world.settle()

    assert (world.rules, world.hunts) == ({}, {})
    assert [(d.state, d.source) for d in change.decisions] == [(state, "")]
    assert says in change.decisions[0].detail


@pytest.mark.parametrize(
    ("body", "edit"),
    [
        pytest.param('reads: [a]\nwants: x\ntitle: "a\\x85b"\n', None, id="title"),
        pytest.param('reads: [a]\nwants: "a\\x85b"\n', None, id="detection"),
        pytest.param(None, 'reads: [a]\nwants: "a\\x85b"\n', id="edit"),
    ],
)
def test_text_the_deploy_repo_cannot_keep_rejects_that_rule_alone(body, edit):
    world = World()
    if body is not None:
        world.items["core"]["one"] = world.items["core"]["one"].model_copy(update={"body": body})
    if edit is not None:
        world.choose(edit=edit)
    world.items["core"]["two"] = item("two")

    change = world.settle()

    assert [rule["origin"]["item"] for rule in world.rules.values()] == ["two"]
    [rejected] = [d for d in change.decisions if d.state == "rejected"]
    assert "can't keep" in rejected.detail


def test_a_rule_keeps_the_time_it_was_made_and_names_the_fields_it_goes_without():
    world = World()
    world.set_item(missing=["User"])
    world.settle()
    assert world.rule()["origin"]["missing"] == ["User"]
    made = world.rule()["created_at"]
    assert made == "2026-12-01T00:00:00+00:00"
    assert Rule.model_validate(world.rule()).created_at == made

    world.today = "2026-12-20"
    world.set_item(title="Renamed")
    world.settle()

    assert (world.rule()["name"], world.rule()["created_at"]) == ("Renamed", made)
    assert world.rule()["origin"]["missing"] == []


def test_a_persons_edit_says_who_wrote_it_and_how_bad_it_is():
    world = World()
    world.set_item(title="Upstream's", level="low", author="Upstream", tags=["attack.t1059"])
    edit = {"reads": ["a"], "wants": "y", "level": "high", "author": "Us", "tags": ["attack.t1105"]}
    world.choose(edit=yaml_dump_string(edit))

    world.settle()

    rule = world.rule()
    said = (rule["name"], rule["severity"], rule["origin"]["author"], rule["origin"]["tags"])
    assert said == ("Upstream's", "high", "Us", ["attack.t1105"])


@pytest.mark.parametrize(
    ("said", "written"),
    [
        pytest.param({"title": "Renamed"}, {"name": "Renamed"}, id="title"),
        pytest.param({"level": "high"}, {"severity": "high"}, id="level"),
        pytest.param({"sql": "a LIKE 'x'"}, {"where_clause": "a LIKE 'x'"}, id="sql_wording"),
    ],
)
def test_what_changes_no_test_is_written_with_no_trial(said, written):
    world = World()
    world.settle()

    world.set_item(**said)
    world.settle()

    assert written.items() <= world.rule().items()
    assert world.counted == []


def test_an_edited_rule_is_counted_by_the_sql_the_runner_runs_for_it():
    world = World()
    world.matches = {("a > 1", "acme"): 900, ("y", "acme"): 800}
    world.settle()

    world.rule()["where_clause"] = "a > 1"
    world.set_item(wants="y")
    world.settle()

    assert sorted(world.counted) == ["a > 1", "y"]
    assert world.rule()["where_clause"] == "a = 'y'"


@pytest.mark.parametrize("newer_text_waits", [False, True], ids=["same_text", "text_taken_back"])
def test_a_rule_edited_by_hand_keeps_its_where_clause(newer_text_waits: bool):
    world = World()
    world.matches = {("y", "acme"): 500}
    world.settle()
    world.rule()["where_clause"] = "a > 1"
    if newer_text_waits:
        world.set_item(wants="y")
        world.settle()
        world.set_item(wants="x")

    world.settle()

    assert world.rule()["where_clause"] == "a > 1"
    assert "next" not in world.rule()
    assert world.counted == []


@pytest.mark.parametrize(
    ("new", "waits"),
    [
        pytest.param({"acme": 50, "beta": 50}, [], id="under_the_limit"),
        pytest.param({"acme": 500, "beta": 5}, [("acme", 500)], id="one_org_over"),
        pytest.param({"acme": 500, "beta": 900}, [("acme", 500), ("beta", 900)], id="both_over"),
    ],
)
def test_a_new_version_replaces_the_old_one_only_where_no_org_gets_noisier(new, waits):
    world = World()
    world.matches = QUIET | {("y", org): n for org, n in new.items()}
    world.settle()

    world.set_item(wants="y")
    change = world.settle()

    assert (world.rule()["where_clause"] == "a = 'y'") is not bool(waits)
    assert ("next" in world.rule()) is bool(waits)
    assert world.runs() == ["acme", "beta"]
    assert [(d.state, d.org, d.matches) for d in change.decisions] == [
        ("version_waiting", *waiting) for waiting in waits
    ]
    world.settle()
    assert world.counted == []


def test_a_waiting_version_comes_in_from_its_counts_when_the_limit_rises():
    world = World()
    world.matches = QUIET | {("y", "acme"): 500, ("y", "beta"): 5}
    world.settle()
    world.set_item(wants="y")
    world.settle()

    world.choose(sources={"wef": {"acme": {"limit": 1000}}})
    world.settle()

    assert world.rule()["where_clause"] == "a = 'y'"
    assert world.entry()["over"] == {"acme": 500}
    assert world.counted == []


def test_a_noisier_version_replaces_one_that_has_grown_noisier_still():
    world = World()
    world.matches = QUIET
    world.settle()

    world.matches = {("x", "acme"): 900, ("x", "beta"): 900, ("y", "acme"): 800}
    world.set_item(wants="y")
    world.settle()

    assert world.rule()["where_clause"] == "a = 'y'"
    assert world.runs() == ["acme", "beta"]
    assert "over" not in world.entry()


def test_a_replacement_tries_a_held_org_again():
    world = World()
    world.matches = NOISY_BETA | {("y", "beta"): 1}
    world.settle()

    world.set_item(wants="y")
    world.settle()

    assert world.runs() == ["acme", "beta"]
    assert "held" not in world.entry()


def test_an_org_stopped_on_the_old_version_is_tried_on_the_new_one():
    world = World()
    world.matches = NOISY_BETA | {("y", "beta"): 9000}
    world.choose(sources={"wef": {"beta": {"limit": 5000}}})
    world.settle()

    world.choose(sources={"wef": {"beta": {"stop": True}}})
    world.set_item(wants="y")
    world.settle()

    assert world.entry()["held"] == {"beta": {"stopped": True}}

    world.choose(sources={"wef": {"beta": {"limit": 5000}}})
    world.settle()

    assert world.entry()["held"] == {"beta": {"matches": 9000}}


def test_a_version_that_cannot_be_counted_waits_a_day():
    world = World()
    world.settle()

    world.set_item(wants="boom")
    change = world.settle()

    assert world.rule()["next"]["uncounted"] == "no memory"
    assert states(change) == [("version_waiting", "acme"), ("version_waiting", "beta")]
    world.settle()
    assert world.counted == []
    world.today = "2026-12-02"
    world.settle()
    assert "boom" in world.counted


def test_a_version_the_old_one_cannot_outlive_replaces_it_untried():
    world = World()
    world.matches = {("y", "acme"): 500}
    world.settle()

    world.sources["wef"] = source(columns="b")
    world.set_item(wants="y", reads="b")
    world.settle()

    assert world.rule()["where_clause"] == "b = 'y'"
    assert world.entry()["held"] == {"acme": {"matches": 500}}


@pytest.mark.parametrize(
    ("change_it", "kept"),
    [
        pytest.param(lambda w: w.set_item(reject="now unreadable"), True, id="old_still_runs"),
        pytest.param(lambda w: w.sources.update(wef=source(columns="b")), False, id="columns_gone"),
    ],
)
def test_an_item_that_cannot_bind_any_more_runs_the_old_while_it_can(change_it, kept):
    world = World()
    world.settle()

    change_it(world)
    change = world.settle()

    assert bool(world.rules) is kept
    assert world.runs() == (["acme", "beta"] if kept else [])
    assert change.decisions


@pytest.mark.parametrize(
    ("meanwhile", "runs"),
    [
        pytest.param(lambda w: None, ["acme", "beta"], id="nothing"),
        pytest.param(lambda w: w.choose(off=True), [], id="off"),
        pytest.param(
            lambda w: w.choose(sources={"wef": {"acme": {"stop": True}}}), ["beta"], id="a_stop"
        ),
        pytest.param(lambda w: w.groups.clear(), [], id="group_gone"),
        pytest.param(lambda w: w.sources.clear(), [], id="sources_gone"),
        pytest.param(
            lambda w: w.groups.update(g=RuleGroup(feed="core", match={}, orgs=["beta"])),
            ["beta"],
            id="org_off_the_group",
        ),
    ],
)
def test_a_feed_pointed_elsewhere_keeps_its_rules_until_that_is_fetched(meanwhile, runs):
    world = World()
    world.settle()
    world.fetched["core"] = FetchRecord.model_validate(
        {**world.feeds["core"].origin, "revision": "r1"}
    )
    world.feeds["core"] = Feed(type="made-up", from_="git", location="https://y/r.git")
    world.set_item(wants="y")
    world.items["core"]["two"] = item("two")
    meanwhile(world)

    change = world.settle()

    assert [rule["where_clause"] for rule in world.rules.values()] == (["a = 'x'"] if runs else [])
    assert world.runs() == runs
    assert world.counted == []
    assert change.decisions == []


def test_a_persons_schedule_survives_the_pass():
    world = World()
    world.settle()
    world.hunts["wef"] |= {"cron": "0 * * * *", "enabled": False, "alerts": {"destinations": ["a"]}}

    world.choose(off=True)
    world.settle()

    hunt = world.hunts["wef"]
    assert (hunt["cron"], hunt["enabled"]) == ("0 * * * *", False)
    assert hunt["alerts"] == {"destinations": ["a"]}


@pytest.mark.parametrize(
    ("set_up", "check"),
    [
        pytest.param(
            lambda w: w.rules.update({rule_name("wef", "core", "one"): {"name": "mine"}}),
            lambda w, c: states(c) == [("name_taken", "")] and w.rule() == {"name": "mine"},
            id="a_persons_rule_at_the_name",
        ),
        pytest.param(
            lambda w: w.blocked.update(wef="unreadable"),
            lambda w, c: w.rules == {} and w.hunts == {},
            id="a_hunt_that_cannot_be_written",
        ),
    ],
)
def test_what_is_not_the_engines_is_left_alone(set_up: Callable, check: Callable):
    world = World()
    set_up(world)

    change = world.settle()

    assert check(world, change)


def test_a_rule_file_that_cannot_be_read_keeps_its_orgs_and_is_never_written():
    world = World()
    world.matches = NOISY_BETA
    world.settle()
    [name] = world.rules
    del world.rules[name]
    world.unreadable = {name}

    change = world.settle()

    assert world.rules == {}
    assert world.entry() == {
        "rule_name": name,
        "orgs": ["acme", "beta"],
        "held": {"beta": {"matches": 4210}},
    }
    assert [(d.state, d.detail) for d in change.decisions] == [
        ("name_taken", f"rules/{name} can't be read")
    ]


def test_overlapping_groups_change_nothing_and_rules_share_org_lists():
    world = World()
    for name in ("two", "three"):
        world.set_item(item_id=name)
    world.groups = {
        "g": RuleGroup(feed="core", include=["one", "two"], orgs=["acme", "beta"]),
        "h": RuleGroup(feed="core", include=["one", "three"], orgs=["acme"]),
    }

    world.settle()

    hunt = world.hunts["wef"]
    assert hunt["org_lists"] == {"a": ["acme"], "b": ["acme", "beta"]}
    named = {entry["rule_name"]: entry["orgs"] for entry in hunt["rules"]}
    assert [named[rule_name("wef", "core", i)] for i in ("one", "two", "three")] == ["b", "b", "a"]


def test_rule_names_are_bounded_and_tell_feeds_apart():
    assert len(rule_name("wef", "core", "a" * 200)) <= 128
    assert rule_name("wef", "core", "a.b") != rule_name("wef", "other", "a.b")
    assert "." not in rule_name("wef", "core", "a..b")


def _wants(world: World) -> str:
    return world.rule()["bound_condition"]["wants"]


def test_a_new_tuning_is_in_the_running_rule_with_no_trial_and_holds_through_a_sync():
    world = World()
    world.settle()

    world.tune("backup", "backup", ["one", "two"])
    world.settle()
    assert (_wants(world), world.counted) == ("x not backup", [])
    assert world.rule()["origin"]["tunings"] == ["backup"]

    world.set_item(wants="y")
    world.settle()
    assert _wants(world) == "y not backup"

    world.choose(edit=item(wants="mine").body)
    world.settle()
    assert _wants(world) == "mine not backup"


@pytest.mark.parametrize("then", ["other", None], ids=["changed", "removed"])
@pytest.mark.parametrize("quiet", [True, False], ids=["quiet", "noisy"])
def test_a_tuning_changed_or_removed_goes_the_way_a_new_text_does(then: str | None, quiet: bool):
    world = World()
    world.tune("backup", "backup")
    world.settle()
    after = f"x not {then}" if then else "x"
    if not quiet:
        world.matches[after, "acme"] = 500

    if then:
        world.tune("backup", then)
    else:
        del world.tunings["backup"]
    change = world.settle()

    assert after in world.counted
    assert _wants(world) == (after if quiet else "x not backup")
    assert ("version_waiting" in {state for state, _ in states(change)}) is not quiet


def test_a_new_tuning_is_in_the_running_version_while_a_newer_text_waits():
    world = World()
    world.settle()
    world.matches = {("y", "acme"): 500, ("y not backup", "acme"): 400}
    world.set_item(wants="y")
    world.settle()

    world.tune("backup", "backup")
    change = world.settle()

    assert _wants(world) == "x not backup"
    assert ("version_waiting", "acme") in states(change)


def test_a_new_tuning_tries_a_held_org_again():
    world = World()
    world.matches["x", "beta"] = 500
    world.settle()

    world.tune("backup", "backup")

    assert states(world.settle()) == []
    [entry] = world.hunts["wef"]["rules"]
    assert "held" not in entry


@pytest.mark.parametrize("runs", [True, False], ids=["rule_runs", "no_rule_yet"])
def test_a_tuning_on_a_field_the_source_lacks_is_named_and_starts_no_rule(runs: bool):
    world = World()
    if runs:
        world.settle()
    world.tune("backup", "backup", on="nowhere")

    [decision] = world.settle().decisions[-1:]

    assert decision.state == "waiting"
    assert "'backup' tests nowhere" in decision.detail
    assert ("goes on without" if runs else "waits for") in decision.detail
    assert bool(world.rules) is runs


def test_a_running_rule_goes_on_without_a_tuning_whose_column_is_gone():
    world = World()
    world.sources["wef"] = source(columns="a b")
    world.tune("backup", "backup", on="b")
    world.settle()
    assert _wants(world) == "x not b backup"

    world.matches["x", "acme"] = 500
    world.sources["wef"] = source(columns="a")
    change = world.settle()

    assert (_wants(world), world.runs(), world.counted) == ("x", ["acme", "beta"], [])
    [decision] = change.decisions
    assert (decision.state, decision.source) == ("waiting", "wef")
    assert "goes on without the rule tuning 'backup'" in decision.detail


def test_a_tuning_that_cannot_bind_holds_up_no_other_change():
    world = World()
    world.tune("early", "early")
    world.settle()

    world.tune("absent", "backup", on="nowhere")
    world.tune("later", "later")
    world.settle()
    assert (_wants(world), world.counted) == ("x not early not later", [])
    assert world.rule()["origin"]["tunings"] == ["early", "later"]

    world.set_item(wants="y")
    world.settle()
    assert _wants(world) == "y not early not later"

    del world.tunings["early"]
    [decision] = world.settle().decisions
    assert _wants(world) == "y not later"
    assert "'absent' tests nowhere" in decision.detail


def test_a_new_tuning_reaches_the_running_version_of_a_text_that_no_longer_binds():
    world = World()
    world.settle()
    world.set_item(wants="y", reads="gone")

    world.tune("backup", "backup")
    world.settle()

    assert _wants(world) == "x not backup"


def test_a_source_that_takes_a_tuning_hides_none_that_does_not():
    world = World()
    world.sources = {"dns": source(name="dns", columns="a b"), "wef": source(columns="a")}
    world.tune("backup", "backup", on="b")

    [decision] = world.settle().decisions

    assert (decision.source, decision.state) == ("wef", "waiting")
    assert [doc["source"] for doc in world.rules.values()] == ["dns"]


def test_a_new_tuning_on_a_rule_edited_by_hand_is_tried_first():
    world = World()
    world.settle()
    world.rule()["where_clause"] = "a > 1"
    world.matches = {("a > 1", "acme"): 5, ("x not backup", "acme"): 500}

    world.tune("backup", "backup")
    change = world.settle()

    assert sorted(world.counted) == ["a > 1", "x not backup"]
    assert world.rule()["where_clause"] == "a > 1"
    assert ("version_waiting", "acme") in states(change)


def test_an_org_that_stops_a_rule_is_counted_afresh_once_it_is_tuned():
    world = World()
    world.matches["x", "acme"] = 500
    world.settle()
    world.choose(sources={"wef": {"acme": {"stop": True}}})
    world.settle()
    world.tune("backup", "backup")
    world.settle()

    world.choose(sources={"wef": {"acme": {}}})
    change = world.settle()

    assert (states(change), world.runs()) == ([], ["acme", "beta"])


def test_an_edit_that_does_not_parse_says_why_with_a_tuning_on_file():
    world = World()
    world.tune("backup", "backup", ["another"])
    world.choose(edit=item(reject="it is cut short").body + "tags: 5\n")

    [decision] = world.settle().decisions

    assert (decision.state, decision.detail) == ("rejected", "it is cut short")


@pytest.mark.parametrize("named", ["one", "Renamed"], ids=["upstream_title", "edit_title"])
def test_a_tuning_names_an_edited_rule_by_either_title(named: str):
    world = World()
    world.choose(edit=item(title="Renamed").body)
    world.tune("backup", "backup", [named])

    world.settle()

    assert world.rule()["origin"]["tunings"] == ["backup"]


def test_a_tuning_that_names_no_rule_here_changes_nothing():
    world = World()
    world.settle()
    before = world.rule()

    world.tune("backup", "backup", ["another"])
    world.settle()

    assert world.rule() == before


def test_a_tuning_changed_as_another_is_added_is_tried_first():
    world = World()
    world.tune("backup", "backup")
    world.settle()
    world.matches["x not other not third", "acme"] = 500

    world.tune("backup", "other")
    world.tune("later", "third")
    change = world.settle()

    assert _wants(world) == "x not backup"
    assert ("version_waiting", "acme") in states(change)
