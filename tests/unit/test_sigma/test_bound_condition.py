#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_bound_condition.py
#  Purpose:      A rule's bound condition is the same once written to a file and read back
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The bound condition through the YAML writer and reader every rule file goes through."""

import copy
from ipaddress import ip_address
from pathlib import Path

import pytest
from sigma.collection import SigmaCollection

from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.sigma.bound_condition import _digest, from_yaml, to_yaml
from dfe_engine.sigma.nodes import (
    ANY,
    ONE,
    AllOf,
    AnyOf,
    Constant,
    Empty,
    Missing,
    Network,
    Not,
    Number,
    Regex,
    SameAs,
    Text,
    Truth,
)
from dfe_engine.sigma.plain_sql import Column
from dfe_engine.sigma.propagation import bind_rule, convert_detection_to_where
from dfe_engine.sigma.rule_fields import RuleFields
from dfe_engine.yaml_utils import yaml_dump, yaml_load
from tests.support.present import present

FIXTURES = Path(__file__).parents[2] / "fixtures" / "sigma"

EVERY_TEST = AllOf(
    (
        AnyOf((Text("a", ("*", ANY, "?", ONE, "it's \\ \n é")), Text(None, (ANY, "x", ANY)))),
        Text("no", ("", ANY), cased=True),
        Text("a", ()),
        Regex(None, "(?i-s)^a\\.b#: $"),
        Not(Number("n", "<=", 5)),
        Number("n", "=", 0.5),
        Number("n", "!=", 2**63),
        Truth("n", False),
        Network("a", ip_address("10.0.0.0"), ip_address("10.255.255.255")),
        Network("a", ip_address("::"), ip_address("fd00::1")),
        SameAs("a", "b", "anywhere", cased=True),
        Missing("b"),
        Empty("b"),
    )
)
FIELDS = {
    "a": Column("`a`"),
    "b": Column("`_json`.`b c`::String", missing="`_json`.`b c` IS NULL"),
    "n": Column("x -> `y`"),
    "no": Column("`l`", many=True),
    None: Column("toString(`_json`)"),
}


def _filed(block, folder):
    """*block* as a rule file gives it back."""
    path = folder / "rule.yaml"
    yaml_dump({"bound_condition": block}, path)
    return yaml_load(path)["bound_condition"]


def test_every_kind_of_test_is_read_back_as_written(tmp_path):
    block = to_yaml(Constant(True), EVERY_TEST, FIELDS, "x = 1")

    read = present(from_yaml(_filed(block, tmp_path), "x = 1"))

    assert (read.log_source, read.condition, read.fields) == (Constant(True), EVERY_TEST, FIELDS)


@pytest.mark.parametrize(
    ("where", "change"),
    [
        pytest.param("x = 1 ", {}, id="where"),
        pytest.param("x = 1", {"condition": {"number": {"limit": 1.0}}}, id="one-as-a-float"),
        pytest.param("x = 1", {"digest": None}, id="digest"),
    ],
)
def test_a_block_or_where_that_was_edited_is_not_read(where, change):
    block = to_yaml(Constant(True), Number("n", "=", 1), FIELDS, "x = 1")
    block["condition"]["number"] |= change.pop("condition", {}).get("number", {})

    assert from_yaml(block | change, where) is None


def test_a_condition_nested_past_what_yaml_can_write_is_refused():
    node = Missing("b")
    for _ in range(200):
        node = Not(node)

    with pytest.raises(ValueError, match="nested more than"):
        to_yaml(Constant(True), node, FIELDS, "x = 1")


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.yml")), ids=lambda path: path.stem)
@pytest.mark.parametrize("standard", ["sigma", "ecs"])
def test_a_sigmahq_rule_is_read_back_as_bound(path, standard, tmp_path):
    rule = SigmaCollection.from_yaml(path.read_text(encoding="utf-8")).rules[0].to_dict()
    names = FieldMapRegistry("").get_map(standard)
    fields = RuleFields(
        {"_json": "JSON"}, standard=standard, steps=names.sigma, mapped=names.mappings, own={}
    )
    bound, converted = bind_rule(rule, fields), convert_detection_to_where(rule, fields)

    read = present(from_yaml(_filed(converted.bound_condition, tmp_path), converted.where))

    assert (read.log_source, read.condition) == (bound.log_source, bound.condition)
    assert all(fields[name] == column for name, column in read.fields.items())


def _set(*path, to):
    def broken(block):
        at = block
        for key in path[:-1]:
            at = at[key]
        at[path[-1]] = to

    return broken


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (_set("form", to=2), "has form 2, and this runner reads 1"),
        (_set("form", to=True), "has form True"),
        (_set("form", to=1.0), "has form 1.0"),
        (lambda block: block.pop("form"), "KeyError"),
        (lambda block: block.pop("condition"), "KeyError"),
        (_set("condition", to=None), "isn't a test: None"),
        (_set("condition", to={}), "isn't a test"),
        (_set("condition", to={"all": []}), "isn't a test"),
        (_set("condition", to={"like": {"field": "a"}}), "isn't a test"),
        (_set("condition", to={"not": True, "all": [True]}), "isn't a test"),
        (_set("condition", to={"text": {"field": "a"}}), "parts"),
        (_set("condition", to={"text": {"field": "a", "parts": [{"wildcard": "%"}]}}), "wildcard"),
        (_set("condition", to={"text": {"field": "a", "parts": ["x"], "case": True}}), "case"),
        (_set("condition", to={"number": {"field": "a", "operator": "=", "limit": "5"}}), "limit"),
        (_set("condition", to={"missing": {"field": "z"}}), "has no column for z"),
        (_set("fields", to=None), "TypeError"),
        (_set("fields", 0, "text", to=5), "text"),
        (_set("fields", 0, "text", to=" "), "has no column for a"),
        (
            _set("condition", to={"network": {"field": "a", "first": "1.1.1.1", "last": "::1"}}),
            "no range goes from 1.1.1.1 to ::1",
        ),
        (_set("fields", 0, "nmae", to="a"), "nmae"),
        (lambda block: block["fields"][0].pop("name"), "KeyError"),
    ],
)
def test_a_block_that_was_broken_by_hand_says_where(change, says):
    block = copy.deepcopy(to_yaml(Constant(True), Missing("a"), FIELDS, ""))
    change(block)
    block["digest"] = _digest(block, "")

    with pytest.raises(ValueError, match="bound condition") as refused:
        from_yaml(block, "")

    assert says in str(refused.value)


@pytest.mark.parametrize("block", [None, [], "x"])
def test_what_is_no_block_is_refused(block):
    with pytest.raises(ValueError, match="bound condition"):
        from_yaml(block, "")
