#  Project:      dfe-engine
#  File:         tests/unit/test_feeds/test_feed_catalogue.py
#  Purpose:      What a fetched tree changes in a catalogue
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A catalogue keeps what it can't be sure upstream dropped, and what a person edited."""

from typing import Any

import pytest

from dfe_engine.feeds import catalogue
from dfe_engine.feeds.catalogue import (
    Parsed,
    catalogue_change,
    large_removal,
    parse_tree,
    stopped_rules,
)
from dfe_engine.feeds.types import Item
from dfe_engine.feeds.upstream import Upstream, UpstreamFile
from tests.support.feed_types import MadeUpType, item_file

ONE = {"id": "one", "title": "One"}
TWO = {"id": "two", "title": "Two"}


def tree(files: dict[str, Any], skipped: dict[str, str] | None = None) -> Upstream:
    """A tree of made-up files: a path to its items, or to its raw text."""
    found = tuple(
        UpstreamFile(path, body if isinstance(body, str) else item_file(*body))
        for path, body in sorted(files.items())
    )
    return Upstream("rev", found, skipped or {})


def change(before: dict, after: dict, *, edited=(), skipped=None, broken=()):
    """The change from the catalogue *before* gives to the one *after* gives."""
    old = catalogue_change(parse_tree(tree(before), MadeUpType()), {}, edited=()).catalogue
    parsed = parse_tree(tree(after, skipped), MadeUpType())
    return catalogue_change(parsed, old, edited=set(edited), broken=broken)


@pytest.mark.parametrize(
    ("before", "after", "edited", "holds", "written", "gone", "dropped"),
    [
        pytest.param({}, {"a.yaml": [ONE, TWO]}, (), "one two", "one two", "", "", id="new"),
        pytest.param({"a.yaml": [ONE]}, {"a.yaml": [ONE]}, (), "one", "", "", "", id="same"),
        pytest.param(
            {"a.yaml": [ONE]}, {"b.yaml": [ONE]}, (), "one", "one", "", "", id="moved_path"
        ),
        pytest.param(
            {"a.yaml": [ONE, TWO]}, {"a.yaml": [TWO]}, (), "two", "", "one", "", id="removed"
        ),
        pytest.param(
            {"a.yaml": [ONE]},
            {"a.yaml": [{**ONE, "retired": True}]},
            (),
            "",
            "",
            "one",
            "",
            id="retired",
        ),
        pytest.param(
            {"a.yaml": [ONE]}, {"a.yaml": []}, ("one",), "one", "one", "", "one", id="edited_gone"
        ),
        pytest.param(
            {"a.yaml": [ONE]},
            {"a.yaml": [{**ONE, "retired": True}]},
            ("one",),
            "one",
            "one",
            "",
            "one",
            id="edited_retired",
        ),
        pytest.param(
            {}, {"a.yaml": [ONE], "b.yaml": [ONE]}, (), "one", "one", "", "", id="same_twice"
        ),
    ],
)
def test_a_tree_changes_the_catalogue(before, after, edited, holds, written, gone, dropped):
    found = change(before, after, edited=edited)

    assert sorted(found.catalogue) == holds.split()
    assert sorted(found.writes) == written.split()
    assert list(found.deletions) == gone.split()
    assert [key for key, item in found.catalogue.items() if item.dropped] == dropped.split()
    assert found.problems == ()


@pytest.mark.parametrize(
    ("before", "after", "skipped", "holds", "gone", "says"),
    [
        pytest.param(
            {"a.yaml": [ONE]},
            {"a.yaml": [ONE], "b.yaml": [{**ONE, "title": "other"}]},
            None,
            "one",
            "",
            "a.yaml and b.yaml",
            id="two_texts_leave_it_as_it_was",
        ),
        pytest.param(
            {},
            {"a.yaml": [ONE], "b.yaml": [{**ONE, "title": "other"}]},
            None,
            "",
            "",
            "neither is taken",
            id="two_texts_take_neither",
        ),
        pytest.param(
            {"a.yaml": [ONE], "b.yaml": [TWO]},
            {"a.yaml": "not: [made up", "b.yaml": []},
            None,
            "one",
            "two",
            "a.yaml:",
            id="unreadable_keeps_its_paths_items",
        ),
        pytest.param(
            {"a.yaml": [ONE]},
            {"a.yaml": "items: [null]"},
            None,
            "one",
            "",
            "a.yaml:",
            id="an_entry_that_is_no_item",
        ),
        pytest.param(
            {"a.yaml": [ONE], "b.yaml": [TWO]},
            {"b.yaml": []},
            {"a.yaml": "it is too large"},
            "one",
            "two",
            "too large",
            id="a_file_left_out_whole_keeps_its_paths_items",
        ),
        pytest.param(
            {"a.yaml": [ONE], "b.yaml": [TWO]},
            {"b.yaml": [], "c.yaml": "nonsense"},
            None,
            "",
            "one two",
            "c.yaml:",
            id="unreadable_at_another_name_holds_no_removal",
        ),
        pytest.param(
            {"old/a.yaml": [ONE], "b.yaml": [TWO]},
            {"b.yaml": [], "new/a.yaml": "nonsense"},
            None,
            "one",
            "two",
            "new/a.yaml:",
            id="a_moved_unreadable_file_keeps_its_items",
        ),
        pytest.param(
            {},
            {"a.yaml": [{"id": "../up"}, {"id": "_fetch"}, ONE]},
            None,
            "one",
            "",
            "is skipped",
            id="bad_ids",
        ),
    ],
)
def test_what_cannot_be_taken_is_named(before, after, skipped, holds, gone, says):
    found = change(before, after, skipped=skipped)

    assert sorted(found.catalogue) == holds.split()
    assert list(found.deletions) == gone.split()
    assert says in " ".join(found.problems)


@pytest.mark.parametrize(
    ("before", "broken", "after", "holds", "left_out"),
    [
        pytest.param({}, "", {"a.yaml": [ONE], "b.yaml": [TWO]}, "one", "two", id="by_path"),
        pytest.param(
            {},
            "two",
            {"a.yaml": [ONE], "b.yaml": [TWO]},
            "two",
            "one",
            id="a_broken_item_read_again_keeps_its_place",
        ),
        pytest.param(
            {},
            "two",
            {"a.yaml": [ONE], "b.yaml": "nonsense"},
            "",
            "one",
            id="a_broken_item_kept_unread_takes_a_place",
        ),
        pytest.param(
            {"b.yaml": [TWO]},
            "",
            {"a.yaml": [ONE], "b.yaml": [TWO]},
            "two",
            "one",
            id="a_stored_item_keeps_its_place",
        ),
        pytest.param(
            {"b.yaml": [TWO]},
            "",
            {"a.yaml": [ONE], "b.yaml": "nonsense"},
            "two",
            "one",
            id="an_item_kept_unread_takes_a_place",
        ),
    ],
)
def test_items_past_the_most_a_feed_holds_are_left_out(
    monkeypatch, before, broken, after, holds, left_out
):
    monkeypatch.setattr(catalogue, "MAX_ITEMS", 1)

    found = change(before, after, broken=broken.split())

    assert sorted(found.catalogue) == holds.split()
    assert found.deletions == ()
    assert f"'{left_out}' is past 1 items" in " ".join(found.problems)


@pytest.mark.parametrize(
    "before",
    [pytest.param({}, id="new"), pytest.param({"a.yaml": [ONE]}, id="stored")],
)
def test_an_item_the_deploy_repo_cannot_keep_stays_as_it_was(before):
    old = change({}, before).catalogue
    items = (Item("one", "body", title="a\x85b"), Item("two", "body"))
    parsed = Parsed(tuple(("a.yaml", item) for item in items), {})

    found = catalogue_change(parsed, old, edited=())

    assert sorted(found.writes) == ["two"]
    assert found.deletions == ()
    assert {key: item for key, item in found.catalogue.items() if key == "one"} == old
    assert "'one' holds a character" in " ".join(found.problems)


def test_nothing_of_another_upstream_is_kept_as_unread():
    old = change({}, {"a.yaml": [ONE], "b.yaml": [TWO]}).catalogue
    parsed = parse_tree(tree({"a.yaml": "one two: [", "c.yaml": []}), MadeUpType())

    found = catalogue_change(parsed, old, edited=(), moved=True)

    assert sorted(found.catalogue) == []
    assert list(found.deletions) == ["one", "two"]


@pytest.mark.parametrize(
    ("files", "moved", "edited", "gone"),
    [
        pytest.param({"a.yaml": [ONE]}, False, (), "two", id="tree_read_whole"),
        pytest.param({"a.yaml": [ONE], "b.yaml": "x: ["}, False, (), "", id="a_file_unread"),
        pytest.param({"a.yaml": [ONE], "b.yaml": "x: ["}, True, (), "two", id="moved"),
        pytest.param(
            {"a.yaml": [ONE, TWO], "b.yaml": [{**TWO, "title": "other"}]},
            False,
            (),
            "",
            id="two_texts",
        ),
        pytest.param(
            {"a.yaml": [ONE, {**TWO, "retired": True}], "b.yaml": "x: ["},
            False,
            (),
            "two",
            id="retired",
        ),
        pytest.param({"a.yaml": [ONE, TWO], "b.yaml": "x: ["}, False, (), "", id="read_again"),
        pytest.param({"a.yaml": [ONE]}, False, ("two",), "", id="edited"),
        pytest.param({"a.yaml": [ONE]}, True, ("two",), "", id="edited_moved"),
    ],
)
def test_a_broken_item_goes_only_where_its_upstream_is_known(files, moved, edited, gone):
    old = change({}, {"a.yaml": [ONE]}).catalogue
    parsed = parse_tree(tree(files), MadeUpType())

    found = catalogue_change(parsed, old, edited=edited, moved=moved, broken=("two",))

    assert list(found.deletions) == gone.split()
    assert any("'two' is kept" in problem for problem in found.problems) is bool(edited)


def test_the_rules_a_change_stops_are_those_no_longer_asked_for():
    running = {"r1": "one", "r2": "two", "r3": "three"}

    stops = stopped_rules(running, lambda item: item != "three", lambda item: item == "one")

    assert stops == ["r2"]


@pytest.mark.parametrize(
    ("stops", "running", "large"),
    [
        pytest.param(21, 100, True, id="over_both"),
        pytest.param(20, 30, False, id="not_over_the_count"),
        pytest.param(21, 200, False, id="not_over_the_share"),
        pytest.param(40, 200, False, id="exactly_the_share"),
        pytest.param(0, 0, False, id="nothing"),
    ],
)
def test_a_large_removal_is_over_both_the_count_and_the_share(stops, running, large):
    assert large_removal(["r"] * stops, running, rules=20, share=0.2) is large
