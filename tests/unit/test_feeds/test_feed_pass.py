#  Project:      dfe-engine
#  File:         tests/unit/test_feeds/test_feed_pass.py
#  Purpose:      The pass over a real deploy repo, with a counter that is told what to say
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The pass commits to main, carries on where it was stopped, and writes nothing it can't read."""

import os
from contextlib import nullcontext
from datetime import date
from pathlib import Path

import pytest

from dfe_engine.api.app import _feed_orgs
from dfe_engine.feeds.change import rule_name
from dfe_engine.feeds.orgs import remove_org_from_feeds
from dfe_engine.feeds.rule_pass import (
    PassState,
    PassStoppedError,
)
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.orgs.registry import OrgRegistry
from tests.support.deploy_remote import remote_files
from tests.support.feed_pass_lab import Lab
from tests.support.feed_types import NAME
from tests.support.feed_world import item

_OUTPUTS = ("config/rules/", "config/hunts/")
_RULE = rule_name("wef", "core", "one")
_NEXT = {"form": NAME, "reads": ["a"], "wants": "y"}


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def test_a_default_install_reads_no_source_and_writes_nothing(lab):
    result = lab.pass_.run()

    assert (result.state, lab.sources_read) == (PassState.SKIPPED, 0)
    assert remote_files(lab.remote, _OUTPUTS) == set()


def test_a_pass_commits_rules_and_hunt_and_says_what_it_turned_on(lab):
    lab.seed()
    lab.counter.matches = {("x", "acme"): 7}
    # The noisiest day decides, wherever in the window it falls.
    lab.counter.matches_on = {("x", "beta", date(2026, 12, 5)): 4210}

    result = lab.pass_.run()

    assert (result.state, result.commits) == (PassState.DONE, 1), result.detail
    assert remote_files(lab.remote, _OUTPUTS) == {
        f"config/rules/{_RULE}.yaml",
        "config/hunts/feeds_wef.yaml",
    }
    assert lab.held_orgs() == ["beta"]
    assert f"on: {_RULE} for acme, 7 a day in its trial, not alerted" in lab.messages()[0]
    assert "for beta" not in lab.messages()[0]
    assert lab.counter.asked == [date(2026, 12, day) for day in range(2, 9)]
    assert lab.followed[-1] == ["feeds_wef"]


def test_a_tenant_that_cannot_be_counted_leaves_the_others_their_count(lab):
    lab.seed()
    lab.counter.matches = {("x", "acme"): 7}
    lab.counter.fails = {("x", "beta"): "too slow"}

    assert lab.pass_.run().state is PassState.DONE

    [entry] = lab.crud.get("hunts", "feeds_wef")["rules"]
    assert entry["held"] == {"beta": {"unmeasured": "too slow", "tried": "2026-12-09"}}
    assert "for acme, 7 a day" in lab.messages()[0]


@pytest.mark.parametrize(
    ("when", "days", "asked"),
    [
        pytest.param("on_ready", 0, 0, id="before_a_commit"),
        pytest.param("meanwhile", 7, 1, id="during_a_trial"),
    ],
)
def test_a_shutdown_ends_a_pass_and_writes_nothing_more(lab, when, days, asked):
    lab.seed()
    feed = {"type": NAME, "from": "git", "location": "https://x/r.git", "trial": {"days": days}}
    lab.put("feeds", "core", feed)
    # A hunt no pass touches, which a pass that ran on would follow.
    lab.put("hunts", "feeds_gone", {"org_lists": {}, "rules": "damaged"})
    setattr(lab.counter, when, lab.pass_.stop)

    result = lab.pass_.run()

    assert (result.state, result.commits) == (PassState.STOPPED, 0)
    assert len(lab.counter.asked) == asked
    assert remote_files(lab.remote, _OUTPUTS) == {"config/hunts/feeds_gone.yaml"}
    assert lab.followed == []


def test_a_pass_with_nothing_new_is_skipped_until_something_changes(lab):
    lab.seed()
    lab.counter.ready_tenants = {"acme"}
    lab.pass_.run()

    assert lab.pass_.run().state is PassState.SKIPPED
    # Hunts that haven't changed aren't followed again within the hour.
    assert lab.followed == [["feeds_wef"]]

    lab.counter.ready_tenants = {"acme", "beta"}

    assert lab.pass_.run().state is PassState.DONE
    assert lab.pass_.run().state is PassState.SKIPPED

    lab.put("rule_groups", "g", {"feed": "core", "match": {}, "orgs": ["acme"]})

    assert lab.pass_.run().commits == 1


def test_a_pass_stopped_part_way_is_finished_by_the_next(lab):
    lab.seed()
    lab.counter.down = True

    stopped = lab.pass_.run()

    assert stopped.state is PassState.STOPPED
    assert remote_files(lab.remote, _OUTPUTS) == set()

    lab.counter.down = False

    assert lab.pass_.run().state is PassState.DONE
    assert f"config/rules/{_RULE}.yaml" in remote_files(lab.remote, _OUTPUTS)


def test_a_change_to_main_during_a_trial_is_worked_out_again(lab):
    lab.seed()
    lab.counter.meanwhile = lambda: lab.put(
        "rule_groups", "g", {"feed": "core", "match": {}, "orgs": ["acme"]}
    )

    result = lab.pass_.run()

    assert result.state is PassState.DONE, result.detail
    [entry] = lab.crud.get("hunts", "feeds_wef")["rules"]
    assert lab.crud.get("hunts", "feeds_wef")["org_lists"][entry["orgs"]] == ["acme"]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda lab: lab.put("rule_choices", "core/one", {"off": True}), id="a_choice_on_main"
        ),
        pytest.param(lambda lab: lab.pass_.forget(), id="the_field_maps"),
    ],
)
def test_a_change_as_a_pass_ends_is_left_for_the_next(lab, change):
    lab.seed()
    lab.pass_.run()
    # A group that changes no output, so the pass has one look and then ends.
    lab.put("rule_groups", "h", {"feed": "core", "match": {}, "orgs": ["acme"]})
    lab.counter.on_ready = lambda: change(lab)

    lab.pass_.run()

    assert lab.counter.on_ready is None
    assert lab.pass_.run().state is PassState.DONE


@pytest.mark.parametrize(
    ("when", "commits"),
    # After a count, beta's needs no other and goes in before acme's next one.
    [("meanwhile", 2), ("on_ready", 1)],
)
def test_tenant_ids_that_change_during_a_pass_are_the_ones_it_writes(lab, when, commits):
    lab.seed()
    lab.counter.ready_tenants = {"acme", "acme-eu", "beta"}
    if when == "on_ready":
        lab.pass_.run()
        lab.put("rule_choices", "core/one", {"sources": {"wef": {"beta": {"stop": True}}}})

    setattr(lab.counter, when, lambda: lab.orgs.update(acme=("acme-eu",)))

    result = lab.pass_.run()

    assert (result.state, result.commits) == (PassState.DONE, commits), result.detail
    written = lab.crud.get("hunts", "feeds_wef")["customer_tenant_ids"]
    assert written == {"acme": ["acme-eu"], "beta": ["beta"]}


def test_a_source_that_changes_during_a_pass_is_read_again(lab):
    lab.seed()
    lab.put("catalogue", "core/two", item("two", reads="b").to_doc())
    lab.counter.meanwhile = lambda: lab.columns.add("b")

    result = lab.pass_.run()

    assert result.state is PassState.DONE, result.detail
    assert rule_name("wef", "core", "two") in lab.crud.list("rules")


@pytest.mark.parametrize(
    "path",
    [
        "config/feeds/core.yaml",
        "config/rule_groups/g.yaml",
        "config/catalogue/core/one.yaml",
        "config/rule_choices/core/one.yaml",
    ],
)
def test_an_input_that_cannot_be_read_stops_the_pass_and_keeps_what_runs(lab, path):
    lab.seed()
    lab.pass_.run()
    before = lab.crud.get("hunts", "feeds_wef")
    lab.write_file(path, "[not: valid")

    result = lab.pass_.run()

    assert result.state is PassState.STOPPED
    assert path.removeprefix("config/").removesuffix(".yaml") in result.detail
    assert lab.crud.get("hunts", "feeds_wef") == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory of any mode")
@pytest.mark.parametrize(
    ("folder", "ran"), [("feeds", False), ("feeds", True), ("rules", True), ("hunts", True)]
)
def test_a_directory_that_cannot_be_listed_stops_the_pass_and_is_named(lab, folder, ran):
    lab.seed()
    if ran:
        lab.pass_.run()
    lab.put("rule_choices", "core/one", {"off": True})
    before = remote_files(lab.remote, _OUTPUTS)
    held = Path(lab.crud.repo.path, "config", folder)
    held.chmod(0)
    try:
        result = lab.pass_.run()
        with pytest.raises(PassStoppedError, match=folder):
            lab.pass_.decisions()
        with pytest.raises(PassStoppedError, match="hunts") if folder == "hunts" else nullcontext():
            lab.pass_.without_rules()
    finally:
        held.chmod(0o700)

    assert result.state is PassState.STOPPED
    assert f"config/{folder}" in result.detail
    assert remote_files(lab.remote, _OUTPUTS) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory of any mode")
def test_an_org_is_not_reported_gone_from_hunts_that_cannot_be_listed(lab):
    lab.seed()
    lab.pass_.run()
    # Only the hunt names acme now, so nothing is committed before it is looked for.
    lab.put("rule_groups", "g", {"feed": "core", "match": {}, "orgs": ["beta"]})
    held = Path(lab.crud.repo.path, "config/hunts")
    held.chmod(0)
    try:
        with pytest.raises(PermissionError):
            remove_org_from_feeds(actor="test", crud=lab.crud, org="acme")
    finally:
        held.chmod(0o700)


@pytest.mark.parametrize(
    ("text", "again"),
    [
        ("[not: valid", False),
        ("- a list\n", False),
        ("origin: {feed: core, item: one, source: wef}\n", True),
        (
            "origin: {feed: core, item: one, source: wef, columns: 1}\nbound_condition: {a: 1}\n",
            True,
        ),
    ],
)
def test_a_damaged_rule_file_is_written_again_only_where_it_is_the_engines(lab, text, again):
    lab.seed()
    lab.pass_.run()
    lab.write_file(f"config/rules/{_RULE}.yaml", text)

    result = lab.pass_.run()

    assert result.state is PassState.DONE, result.detail
    assert [d.state for d in result.decisions] == ([] if again else ["name_taken"])
    stored = Path(lab.crud.repo.path, f"config/rules/{_RULE}.yaml").read_text(encoding="utf-8")
    assert ("where_clause: a = 'x'" in stored) is again
    assert (stored == text) is not again
    assert lab.held_orgs() == []


@pytest.mark.parametrize(
    "waiting",
    [
        {"tried": "2026-12-08"},
        {"bound_condition": _NEXT},
        {"bound_condition": _NEXT, "tried": "2026-12-08", "counts": {"acme": "many"}},
        {"bound_condition": _NEXT, "tried": "2026-12-08", "was": 7},
    ],
)
def test_a_waiting_version_with_a_damaged_figure_is_counted_again(lab, waiting):
    lab.seed()
    lab.pass_.run()
    lab.put("catalogue", "core/one", item(wants="y").to_doc())
    lab.counter.matches = {("y", "acme"): 500}
    lab.put("rules", _RULE, {**lab.crud.get("rules", _RULE), "next": waiting})

    result = lab.pass_.run()

    assert result.state is PassState.DONE, result.detail
    assert lab.crud.get("rules", _RULE)["next"]["counts"] == {"acme": 500, "beta": 0}


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("[not: valid", "can't be read"),
        ("cron: '* * * * *'\n", "a person's hunt"),
        *[
            (f"org_lists: {lists}\nrules: [{entry}]\n", "an entry the engine doesn't write")
            for lists, entry in [
                ("{a: acme}", ""),
                ("{a: [1]}", ""),
                ("{a: [acme]}", "a"),
                ("{a: [acme]}", "{rule_name: x, orgs: b}"),
                ("{a: [acme]}", "{rule_name: x, orgs: [acme]}"),
                ("{a: [acme]}", "{orgs: a}"),
                ("{a: [acme]}", "{rule_name: x, orgs: a, held: [acme]}"),
                ("{a: [acme]}", "{rule_name: x, orgs: a, held: {acme: 1}}"),
                ("{a: [acme]}", "{rule_name: x, orgs: a, held: {acme: {}}}"),
                ("{a: [acme]}", "{rule_name: x, orgs: a, held: {acme: {matches: many}}}"),
                ("{a: [acme]}", "{rule_name: x, orgs: a, held: {acme: {unmeasured: 1}}}"),
                ("{a: [acme]}", "{rule_name: x, orgs: a, over: {acme: true}}"),
                ("{a: [acme]}", "{rule_name: x, orgs: a, over: 7}"),
            ]
        ],
    ],
)
def test_a_hunt_that_is_not_as_the_engine_writes_it_holds_back_its_source_alone(lab, text, why):
    lab.seed()
    lab.pass_.run()
    lab.write_file("config/hunts/feeds_wef.yaml", text)
    lab.names.append("okta")

    result = lab.pass_.run()

    assert result.state is PassState.DONE, result.detail
    assert why in lab.pass_.without_rules()["wef"]
    stored = Path(lab.crud.repo.path, "config/hunts/feeds_wef.yaml")
    assert stored.read_text(encoding="utf-8") == text
    assert "feeds_okta" in lab.crud.list("hunts")
    assert lab.followed[-1] == ["feeds_okta"] or "org_lists" in text


def test_an_org_taken_off_leaves_every_hunt_that_does_not_name_it(lab):
    lab.seed()
    lab.put("rule_groups", "g", {"feed": "core", "match": {}, "orgs": ["acme"]})
    lab.pass_.run()
    lab.put("hunts", "feeds_mine", {"customers": ["beta"], "rules": [{"rule_name": "mine"}]})
    lab.put("hunts", "feeds_idle", {"cron": "0 * * * *", "org_lists": {}, "rules": []})
    before = {name: lab.crud.get("hunts", name) for name in lab.crud.list("hunts")}

    assert remove_org_from_feeds(actor="test", crud=lab.crud, org="beta") == []
    assert {name: lab.crud.get("hunts", name) for name in lab.crud.list("hunts")} == before

    remove_org_from_feeds(actor="test", crud=lab.crud, org="acme")

    assert lab.crud.list("hunts") == ["feeds_idle", "feeds_mine"]


def test_an_org_dropping_a_tenant_id_keeps_its_place_in_the_pass(tmp_path):
    registry = OrgRegistry(tmp_path / "orgs")
    registry.create("acme", org_ids=["acme", "acme-old"])

    with registry.deletes.marking("acme", ["acme-old"]):
        assert registry.deletes.names() == ["acme"]
        assert _feed_orgs(registry) == {"acme": ("acme", "acme-old")}


def test_a_source_whose_table_cannot_be_worked_out_keeps_what_runs(lab):
    lab.seed()
    lab.pass_.run()
    lab.unbuilt = {"wef": "its table can't be worked out: SchemaBuildError"}
    lab.put("rule_choices", "core/one", {"off": True})

    result = lab.pass_.run()

    assert (result.state, result.commits) == (PassState.DONE, 0), result.detail
    assert f"config/rules/{_RULE}.yaml" in remote_files(lab.remote, _OUTPUTS)


def test_a_source_left_out_loses_its_rules_and_is_named_with_why(lab):
    lab.seed()
    lab.pass_.run()
    lab.names = []
    lab.left_out = {"wef": "it is disabled"}

    result = lab.pass_.run()

    assert result.state is PassState.DONE, result.detail
    assert remote_files(lab.remote, _OUTPUTS) == set()
    assert lab.pass_.without_rules() == {"wef": "it is disabled"}


def test_outputs_go_to_main_where_writes_are_reviewed(lab):
    lab.seed()
    lab.posture = WritePosture(environment="production", mode="team")

    result = lab.pass_.run()

    assert (result.state, result.commits) == (PassState.DONE, 1), result.detail
    assert f"config/rules/{_RULE}.yaml" in remote_files(lab.remote, _OUTPUTS)


def test_a_pass_another_engine_runs_is_left_to_it(lab):
    lab.seed()
    lab.held = None

    assert lab.pass_.run().state is PassState.BUSY
    assert remote_files(lab.remote, _OUTPUTS) == set()


def test_a_pass_that_loses_its_lease_writes_nothing(lab):
    lab.seed()
    lab.held.lost.set()

    assert lab.pass_.run().state is PassState.STOPPED
    assert remote_files(lab.remote, _OUTPUTS) == set()


def test_what_waits_is_worked_out_from_main(lab):
    lab.seed()
    lab.counter.matches = {("x", "beta"): 4210}
    lab.pass_.run()

    [decision] = lab.pass_.decisions()

    assert (decision.state, decision.org, decision.matches) == ("noisy", "beta", 4210)


def test_decisions_are_refused_where_an_input_cannot_be_read(lab):
    lab.seed()
    lab.write_file("config/rule_groups/g.yaml", "[not: valid")

    with pytest.raises(PassStoppedError):
        lab.pass_.decisions()
