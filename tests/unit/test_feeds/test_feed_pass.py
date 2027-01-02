#  Project:      dfe-engine
#  File:         tests/unit/test_feeds/test_feed_pass.py
#  Purpose:      The pass over a real deploy repo, with a counter that is told what to say
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The pass commits to main, carries on where it was stopped, and writes nothing it can't read."""

import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from typing import override

import pytest

from dfe_engine.api.app import _feed_orgs
from dfe_engine.feeds.change import rule_name
from dfe_engine.feeds.orgs import remove_org_from_feeds
from dfe_engine.feeds.rule_pass import (
    FeedsLoadingError,
    PassState,
    PassStoppedError,
    RulePass,
    _take_rules,
)
from dfe_engine.feeds.trial import TrialUnavailableError
from dfe_engine.feeds.types import Binding, SourceView, Tuning
from dfe_engine.gitcrud.routing import WritePosture
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.yaml_utils import yaml_dump_string
from tests.support.deploy_remote import remote_files
from tests.support.feed_pass_lab import Lab
from tests.support.feed_types import NAME, TallyingType
from tests.support.feed_world import item, tuning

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


def _turn_off(lab: Lab) -> None:
    lab.put("rule_choices", "core/one", {"off": True})


def _as_the_inputs_are_read(lab: Lab) -> list[threading.Thread]:
    lab.counter.on_ready = lambda: _turn_off(lab)
    return []


def _during_a_trial(lab: Lab) -> list[threading.Thread]:
    lab.counter.meanwhile = lambda: _turn_off(lab)
    return []


def _between_the_read_and_the_commit(lab: Lab) -> list[threading.Thread]:
    put_many = lab.crud.put_many

    def choose_first(*args, **kwargs):
        lab.crud.put_many = put_many
        _turn_off(lab)
        return put_many(*args, **kwargs)

    lab.crud.put_many = choose_first
    return []


def _during_the_pass_s_push(lab: Lab) -> list[threading.Thread]:
    repo, chooser = lab.crud.repo, threading.Thread(target=_turn_off, args=(lab,))
    push = repo._push_commit

    def push_with_a_choice_waiting(refspec: bytes, sha: str):
        repo._push_commit = push
        chooser.start()
        return push(refspec, sha)

    repo._push_commit = push_with_a_choice_waiting
    return [chooser]


@pytest.mark.parametrize(
    ("cross", "crosses_the_push"),
    [
        pytest.param(_as_the_inputs_are_read, False, id="as_the_inputs_are_read"),
        pytest.param(_during_a_trial, False, id="during_a_trial"),
        pytest.param(_between_the_read_and_the_commit, False, id="between_the_read_and_the_commit"),
        pytest.param(_during_the_pass_s_push, True, id="during_the_pass_s_push"),
    ],
)
def test_a_choice_that_crosses_a_pass_is_kept_and_counted(lab, cross, crosses_the_push):
    lab.seed()
    choosers = cross(lab)

    assert lab.pass_.run().state is PassState.DONE
    for chooser in choosers:
        chooser.join(60)
    if crosses_the_push:
        # Skipped when the first pass looked again after the choice landed.
        assert lab.pass_.run().state in {PassState.DONE, PassState.SKIPPED}

    files = remote_files(lab.remote, (*_OUTPUTS, "config/rule_choices/"))
    assert "config/rule_choices/core/one.yaml" in files
    assert f"config/rules/{_RULE}.yaml" not in files
    # A rule turned off before the pass committed it never reaches main.
    assert any(f"on: {_RULE}" in message for message in lab.messages()) is crosses_the_push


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


def test_a_source_enabled_while_the_pass_reads_keeps_its_rules(lab):
    lab.seed()
    lab.pass_.run()
    lab.names = []
    read, reads = lab.sources, []

    def enabled_after_the_read():
        found = read()
        reads.append(found)
        # The first read only asks whether anything changed.
        if len(reads) == 2:
            lab.names = ["wef"]
            lab.write_file("config/sources/wef.yaml", "enabled: true\n")
        return found

    lab.sources = enabled_after_the_read

    result = lab.pass_.run()

    assert result.state is PassState.DONE, result.detail
    assert lab.crud.list("rules") == [_RULE]
    assert not [message for message in lab.messages() if "removed" in message]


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
    ("folder", "ran"),
    [("feeds", False), ("feeds", True), ("rules", True), ("hunts", True), ("sources", True)],
)
def test_a_directory_that_cannot_be_listed_stops_the_pass_and_is_named(lab, folder, ran):
    lab.seed()
    lab.write_file("config/sources/wef.yaml", "enabled: true\n")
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
        (
            "origin: {feed: core, item: one, source: wef}\nbound_condition: {form: a, 2: x}\n",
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
        {"bound_condition": {**_NEXT, 2: "x"}, "tried": "2026-12-08"},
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


def test_an_org_is_taken_off_a_hunt_whose_customer_lists_are_empty(lab):
    lab.seed()
    lab.pass_.run()
    hunt = lab.crud.get("hunts", "feeds_wef")
    lab.put("hunts", "feeds_wef", hunt | {"customers": None, "customer_tenant_ids": None})

    remove_org_from_feeds(actor="test", crud=lab.crud, org="acme")

    assert list(lab.crud.get("hunts", "feeds_wef")["org_lists"].values()) == [["beta"]]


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
    assert lab.pass_.decisions() == ()
    lab.write_file("config/rule_groups/g.yaml", "[not: valid")

    with pytest.raises(PassStoppedError):
        lab.pass_.decisions()


def _tallying(lab: Lab, **item_kw) -> TallyingType:
    kind = TallyingType()
    lab.types = {NAME: kind}
    lab.seed()
    lab.put("catalogue", "core/one", item(**item_kw).to_doc())
    return kind


def _a_setting(name: str, value: object):
    def change(lab: Lab, kind: TallyingType) -> None:
        setattr(kind, name, value)
        lab.pass_.forget()

    return change


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda lab, _: lab.put("catalogue", "core/one", item(wants="y").to_doc()),
            id="item_text",
        ),
        pytest.param(lambda lab, _: lab.columns.add("b"), id="source_column"),
        pytest.param(lambda lab, _: setattr(lab, "table", "moved"), id="source_table"),
        pytest.param(lambda lab, _: lab.column_types.update(a="String"), id="column_type"),
        pytest.param(lambda lab, _: lab.definition.update(views=[]), id="source_definition"),
        pytest.param(lambda lab, _: setattr(lab, "database", "other"), id="data_database"),
        pytest.param(_a_setting("field_map", {"Image": "a"}), id="field_map"),
        pytest.param(_a_setting("default_standard", "ecs"), id="default_standard"),
        pytest.param(_a_setting("setting", 2), id="engine_setting"),
    ],
)
def test_what_waits_is_what_a_new_pass_says_after_one_thing_changes(lab, change):
    kind = _tallying(lab)
    before = lab.pass_.decisions()

    change(lab, kind)
    after = lab.pass_.decisions()

    assert after == RulePass(lab.deps).decisions()
    assert after != before


def test_a_new_day_drops_the_count_that_failed_the_day_before(lab):
    _tallying(lab, wants="bound")
    lab.counter.fails = {("bound", "beta"): "too slow"}
    assert lab.pass_.run().state is PassState.DONE
    before = lab.pass_.decisions()

    lab.today = date(2026, 12, 10)
    after = lab.pass_.decisions()

    assert [(d.state, d.org) for d in before] == [("unmeasured", "beta")]
    assert after == RulePass(lab.deps).decisions() == ()


def test_a_source_that_becomes_ready_between_two_reads_changes_the_answer(lab):
    _tallying(lab, wants="bound")
    lab.counter.ready_tenants = {"acme"}
    before = lab.pass_.decisions()

    lab.counter.ready_tenants = {"acme", "beta"}

    assert [(d.state, d.org) for d in before] == [("waiting", "beta")]
    assert lab.pass_.decisions() == ()


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda _: None, id="nothing"),
        pytest.param(
            lambda lab: lab.put("rule_groups", "h", {"feed": "core", "orgs": ["acme"]}),
            id="something_no_binding_reads",
        ),
    ],
)
def test_an_item_that_has_not_changed_is_not_bound_again(lab, change):
    kind = _tallying(lab)
    before = lab.pass_.decisions()
    bound = kind.binds

    change(lab)

    assert lab.pass_.decisions() == before
    assert kind.binds == bound == 1


def test_only_the_last_work_outs_bindings_are_kept(lab):
    kind = _tallying(lab)
    for wants in ("x", "y", "x"):
        lab.put("catalogue", "core/one", item(wants=wants).to_doc())
        lab.pass_.decisions()

    assert kind.binds == 3


def test_reads_beside_a_pass_each_give_a_whole_answer(lab):
    _tallying(lab, wants="bound")
    lab.counter.matches = {("bound", "beta"): 4210}
    before = lab.pass_.decisions()
    amid: list[tuple[list, tuple]] = []

    def read_amid() -> None:
        with ThreadPoolExecutor(max_workers=3) as pool:
            reads = [pool.submit(lab.pass_.decisions) for _ in range(4)]
            given = [read.result(60) for read in reads]
        amid.append((given, RulePass(lab.deps).decisions()))

    lab.counter.meanwhile = read_amid
    ran = lab.pass_.run()

    assert (ran.state, ran.commits > 0) == (PassState.DONE, True), ran.detail
    [(given, then)] = amid
    assert given == [then] * 4
    after = lab.pass_.decisions()
    assert after == RulePass(lab.deps).decisions()
    assert after != before


class _Held(TallyingType):
    """The made-up type, held in its first bind until it is let go."""

    def __init__(self) -> None:
        super().__init__()
        self.inside = threading.Event()
        self.let_go = threading.Event()
        self.bound = threading.Event()

    @override
    def bind(self, body: str, tunings: Sequence[Tuning], source: SourceView) -> Binding:
        self.inside.set()
        self.let_go.wait(60)
        self.bound.set()
        return super().bind(body, tunings, source)


@pytest.mark.parametrize(
    "running",
    [
        pytest.param(lambda lab: lab.pass_.decisions, id="a_read"),
        pytest.param(lambda lab: lab.pass_.run, id="a_pass"),
    ],
)
def test_a_read_waits_for_the_work_out_that_is_running(
    lab, running: Callable[[Lab], Callable[[], object]]
):
    kind = _Held()
    lab.types = {NAME: kind}
    lab.seed()

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(running(lab))
            assert kind.inside.wait(60)
            lab.read_wait = 0
            with pytest.raises(FeedsLoadingError):
                lab.pass_.decisions()
            lab.read_wait = 60
            second = pool.submit(lab.pass_.decisions)
        finally:
            kind.let_go.set()
        first.result(60)
        answer = second.result(60)

    assert kind.binds == 1
    assert answer == RulePass(lab.deps).decisions()


def test_a_work_out_that_fails_gives_its_error_and_keeps_nothing(lab):
    lab.seed()

    def fail() -> None:
        raise TrialUnavailableError("ClickHouse is down")

    lab.counter.on_ready = fail
    with pytest.raises(TrialUnavailableError):
        lab.pass_.decisions()

    assert lab.pass_.decisions() == RulePass(lab.deps).decisions()


def _down() -> None:
    raise TrialUnavailableError("ClickHouse is down")


@pytest.mark.parametrize(
    ("edited", "given"),
    [
        pytest.param(False, True, id="nothing_changed"),
        pytest.param(True, False, id="main_changed"),
    ],
)
def test_a_count_read_gives_the_last_answer_while_a_newer_one_is_slow(
    lab, edited: bool, given: bool
):
    lab.seed()
    lab.counter.ready_tenants = {"acme"}
    last = lab.pass_.decisions()
    inside, let_go = threading.Event(), threading.Event()
    lab.counter.on_ready = lambda: (inside.set(), let_go.wait(60))
    if edited:
        lab.put("rule_groups", "g", {"feed": "core", "match": {}, "orgs": ["beta"]})
    lab.count_wait = 0

    try:
        # Starts the check, which may not have seen the edit when this read gives up.
        lab.pass_.decisions_soon()
        assert inside.wait(60)
        meanwhile = lab.pass_.decisions_soon()
    finally:
        let_go.set()
    lab.count_wait = 60

    assert last
    assert meanwhile == (last if given else None)
    assert lab.pass_.decisions_soon() == RulePass(lab.deps).decisions()


def test_a_work_out_that_failed_for_a_count_read_is_done_again_for_the_next(lab):
    lab.seed()
    lab.counter.on_ready = _down
    assert lab.pass_.decisions_soon() is None

    first = lab.pass_.decisions()
    assert first == RulePass(lab.deps).decisions()
    lab.counter.on_ready = _down

    assert lab.pass_.decisions_soon() == first


def test_a_stopped_pass_does_not_wait_for_a_reads_work_out(lab):
    kind = _Held()
    lab.types = {NAME: kind}
    lab.seed()
    lab.read_wait = 0

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with pytest.raises(FeedsLoadingError):
                lab.pass_.decisions()
            assert kind.inside.wait(60)
            lab.pass_.stop()
            result = pool.submit(lab.pass_.run).result(90)
            held = not kind.bound.is_set()
            daemons = {t.daemon for t in threading.enumerate() if t.name == "feeds-read"}
        finally:
            kind.let_go.set()

    assert (result.state, held, daemons) == (PassState.STOPPED, True, {True})


def test_a_rule_file_is_parsed_again_only_when_its_bytes_change(lab):
    lab.seed()
    assert lab.pass_.run().state is PassState.DONE
    [name] = lab.crud.list("rules")
    first = _take_rules(lab.crud)()[0][name]

    assert _take_rules(lab.crud)()[0][name] is first

    lab.put("rules", name, {**first, "severity": "low"})
    assert _take_rules(lab.crud)()[0][name]["severity"] == "low"


class _PerPass(TallyingType):
    def __init__(self) -> None:
        super().__init__()
        self.passes: list[TallyingType] = []

    @override
    def for_pass(self) -> TallyingType:
        self.passes.append(TallyingType())
        return self.passes[-1]


def test_each_work_out_binds_with_a_type_of_its_own(lab):
    kind = _PerPass()
    lab.types = {NAME: kind}
    lab.seed()
    lab.pass_.decisions()
    lab.put("catalogue", "core/one", item(wants="y").to_doc())
    lab.pass_.decisions()

    assert [held.binds for held in kind.passes] == [1, 1]
    assert kind.binds == 0


def test_the_same_text_is_bound_by_each_feed_s_own_type(lab):
    second = TallyingType()
    second.setting = 2
    lab.types = {NAME: TallyingType(), "second": second}
    lab.seed()
    lab.put("feeds", "more", {"type": "second", "from": "git", "location": "https://x/m.git"})
    lab.put("catalogue", "more/one", item().to_doc())
    lab.put("rule_groups", "h", {"feed": "more", "match": {}, "orgs": ["acme"]})

    found = lab.pass_.decisions()

    assert [d.feed for d in found] == ["core", "more"]
    assert found[0].detail != found[1].detail


def test_sources_that_differ_in_name_alone_are_each_bound(lab):
    _tallying(lab)
    lab.table = "shared"
    lab.names = ["a_src", "wef"]

    [waiting] = lab.pass_.decisions()

    assert "'a_src'" in waiting.detail
    assert "'wef'" in waiting.detail


def test_each_rule_is_named_from_its_own_text(lab):
    lab.seed()
    lab.put("catalogue", "core/one", item(title="First").to_doc())
    lab.put("catalogue", "core/two", item("two", title="Second").to_doc())

    assert lab.pass_.run().state is PassState.DONE

    names = [lab.crud.get("rules", name)["name"] for name in lab.crud.list("rules")]
    assert sorted(names) == ["First", "Second"]


@pytest.mark.parametrize(
    "text",
    [
        "title: cut short\n",
        yaml_dump_string(tuning("a")) + "# " + "x" * 65_536,
        yaml_dump_string(tuning("a")).replace("not selection", "not " * 9000 + "selection"),
    ],
    ids=["cut_short", "too_long", "too_deep"],
)
def test_a_tuning_is_worked_in_by_the_next_pass_and_a_broken_one_stops_it(lab, text: str):
    lab.seed()
    lab.pass_.run()
    lab.put("rule_tunings", "backup", tuning("backup"))

    assert lab.pass_.run().state is PassState.DONE
    [name] = lab.crud.list("rules")
    tuned = lab.crud.get("rules", name)
    assert tuned["bound_condition"]["wants"] == "x not backup"

    lab.write_file("config/rule_tunings/broken.yaml", text)
    stopped = lab.pass_.run()

    assert stopped.state is PassState.STOPPED
    assert "rule_tunings/broken" in stopped.detail
    assert lab.crud.get("rules", name) == tuned
