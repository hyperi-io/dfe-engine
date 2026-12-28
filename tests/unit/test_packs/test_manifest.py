#  Project:      dfe-engine
#  File:         tests/unit/test_packs/test_manifest.py
#  Purpose:      The pack folder format, and filling its parameters
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What makes a pack folder valid, and how a parameter reaches its content."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dfe_engine.packs.manifest import (
    MAX_DEPTH,
    MAX_FILE_BYTES,
    PackError,
    fill,
    load_pack,
    pack_names,
)
from dfe_engine.yaml_utils import yaml_dump

pytestmark = pytest.mark.unit


def _manifest(**changes: Any) -> dict[str, Any]:
    return {
        "name": "bakery",
        "title": "Bakery ovens",
        "version": "1.2.3",
        "summary": "Oven temperatures and a rule for a cold one.",
        "licence": "BUSL-1.1",
        **changes,
    }


def _bakery(root: Path, **changes: Any) -> Path:
    """A valid pack folder, its manifest changed by *changes*."""
    folder = root / "bakery"
    (folder / "rules").mkdir(parents=True)
    yaml_dump(_manifest(**changes), folder / "pack.yaml")
    yaml_dump({"name": "cold-oven", "severity": "low"}, folder / "rules" / "cold-oven.yaml")
    return folder


def _write(relative: str, text: str) -> Callable[[Path], None]:
    def change(folder: Path) -> None:
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    return change


def _link(relative: str) -> Callable[[Path], None]:
    def change(folder: Path) -> None:
        outside = folder.parent / "outside.yaml"
        outside.write_text("name: outside\n", encoding="utf-8")
        (folder / relative).symlink_to(outside)

    return change


def _link_directory(folder: Path) -> None:
    outside = folder.parent / "elsewhere"
    outside.mkdir()
    (folder / "hunts").symlink_to(outside)


def _over_the_whole_limit(folder: Path) -> None:
    """Write files each under the limit of one, over the limit of a pack with the manifest."""
    with (folder / "pack.yaml").open("a", encoding="utf-8") as manifest:
        manifest.write("# " + "x" * (MAX_FILE_BYTES // 2) + "\n")
    for at in range(8):
        padding = "x" * (MAX_FILE_BYTES - 100)
        (folder / "rules" / f"r{at}.yaml").write_text(f"name: r{at}\nx: {padding}\n", "utf-8")


def _empty(folder: Path) -> None:
    (folder / "rules" / "cold-oven.yaml").unlink()


def test_a_folder_that_cannot_be_read_is_a_broken_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.iterdir

    def refused(path: Path) -> Any:
        if path.name == "rules":
            raise PermissionError("not yours")
        return real(path)

    folder = _bakery(tmp_path)
    monkeypatch.setattr(Path, "iterdir", refused)

    with pytest.raises(PackError, match="it can't be read: not yours"):
        load_pack(folder)


def test_a_folder_reads_as_its_manifest_and_content(tmp_path: Path) -> None:
    folder = _bakery(tmp_path)
    _write("console/dashboards/ovens.json", json.dumps({"tiles": []}))(folder)

    pack = load_pack(folder)

    assert (pack.manifest.name, pack.manifest.version) == ("bakery", "1.2.3")
    assert {(item.kind, item.name) for item in pack.items} == {
        ("rules", "cold-oven"),
        ("console/dashboards", "ovens"),
    }


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_write("rules/run.py", "print()"), "rules/run.py is not a .yaml or .json file"),
        (_write("README.md", "hello"), "README.md is not a .yaml or .json file"),
        (_write("rules/.hidden", ""), "rules/.hidden is not a .yaml or .json file"),
        (_write("notes.yaml", "a: 1"), "notes.yaml is not in a content directory"),
        (_write("console/x.json", "{}"), "console/x.json is not in a content directory"),
        (_write("events/one.yaml", "a: 1"), "events/ is not a content directory"),
        (_write("rules/deep/x.yaml", "name: x"), "rules/deep/ is not a content directory"),
        (_link("rules/linked.yaml"), "rules/linked.yaml is a symlink"),
        (_link_directory, "hunts is a symlink"),
        (_write("rules/other.yaml", "name: cold-oven"), "its 'name' is not the file's name"),
        (_write("rules/cold-oven.json", '{"name": "cold-oven"}'), "has the same name"),
        (_write("rules/list.yaml", "- a"), "it does not hold a mapping"),
        (_write("rules/broken.yaml", "a: ["), "rules/broken.yaml: "),
        (_write("rules/open.yaml", "name: open\nx: ${unknown}"), "names no parameter"),
        (_write("rules/open.yaml", "name: open\nx: ${unknown"), "is not closed"),
        (_write("rules/open.yaml", "name: open\n${a}: x"), "only values are filled"),
        (_empty, "it holds no content"),
        (
            _write("rules/big.yaml", "name: big\nx: " + "x" * MAX_FILE_BYTES),
            "rules/big.yaml: it is",
        ),
        (_over_the_whole_limit, "its files are over"),
        (_write("rules/open.yaml", "name: open\n1: x"), "key 1 isn't text"),
        (_write("rules/open.yaml", "name: open\na: {on: x, true: y}"), "isn't text"),
        (_write("rules/deep.json", '{"a":' * 5000 + "1" + "}" * 5000), "rules/deep.json: it nests"),
        (_write("rules/deep.yaml", "a: " + "[" * 5000 + "]" * 5000), "nested deeper than"),
        (
            _write("rules/deep.yaml", "name: deep\na: " + "[" * MAX_DEPTH + "]" * MAX_DEPTH),
            f"it nests over {MAX_DEPTH} deep",
        ),
        (_write("rules/twice.json", '{"name": "twice", "a": 1, "a": 2}'), "the key a twice"),
        (
            _write("rules/twice.json", '{"name": "twice", "b": [{"a": 1, "a": 2}]}'),
            "the key a twice",
        ),
    ],
)
def test_one_bad_entry_makes_the_whole_pack_invalid(
    tmp_path: Path, change: Callable[[Path], None], reason: str
) -> None:
    folder = _bakery(tmp_path)
    change(folder)

    with pytest.raises(PackError) as refused:
        load_pack(folder)

    assert reason in str(refused.value)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"colour": "red"}, "colour"),
        ({"needs": {"cheese": True}}, "needs.cheese"),
        ({"needs": {"dfe": "whatever"}}, "needs.dfe"),
        ({"needs": {"packs": ["Not A Name"]}}, "needs.packs.0"),
        ({"covers": {"ovens": ["system.auth"]}}, "covers.ovens: the pack has no such source"),
        ({"version": "1.2"}, "version"),
        ({"version": "01.2.3"}, "version"),
        ({"title": " "}, "title"),
        ({"name": "florist"}, "calls it 'florist'"),
        ({"name": "../bakery"}, "name"),
        ({"parameters": {"Hot": {"type": "integer", "description": "x"}}}, "parameters.Hot"),
        ({"parameters": {"hot": {"type": "oven", "description": "x"}}}, "parameters.hot.type"),
        ({"parameters": {"hot": {"type": "integer"}}}, "parameters.hot.description"),
        (
            {"parameters": {"hot": {"type": "integer", "description": "x", "default": "9"}}},
            "'9' is not of type integer",
        ),
        ({"version": "1.\u0662.3"}, "version"),
        ({"needs": {"packs": ["bakery"]}}, "can't need itself"),
        (
            {"parameters": {"shop_token": {"type": "string", "description": "x"}}},
            "'shop_token' holds a credential: mark it secret",
        ),
        (
            {"parameters": {"key": {"type": "integer", "description": "x", "secret": True}}},
            "a secret parameter is a string or a list",
        ),
        (
            {"parameters": {"api_keys": {"type": "list", "description": "x"}}},
            "'api_keys' holds a credential: mark it secret",
        ),
        (
            {"parameters": {"data_database": {"type": "string", "description": "x"}}},
            "the engine fills 'data_database' by itself",
        ),
        (
            {
                "parameters": {
                    "key": {
                        "type": "string",
                        "description": "x",
                        "secret": True,
                        "default": "hunter2",
                    }
                }
            },
            "it takes a reference to a secret",
        ),
    ],
)
def test_a_manifest_outside_the_format_is_refused(
    tmp_path: Path, changes: dict[str, Any], reason: str
) -> None:
    with pytest.raises(PackError) as refused:
        load_pack(_bakery(tmp_path, **changes))

    assert reason in str(refused.value)


def test_a_folder_with_no_manifest_is_not_a_pack(tmp_path: Path) -> None:
    _bakery(tmp_path)
    (tmp_path / "empty").mkdir()

    assert pack_names(tmp_path) == ["bakery"]
    with pytest.raises(PackError, match="a real folder and a real file"):
        load_pack(tmp_path / "empty")


def test_a_manifest_that_is_a_link_is_not_read(tmp_path: Path) -> None:
    folder = _bakery(tmp_path)
    (folder / "pack.yaml").rename(tmp_path / "elsewhere.yaml")
    (folder / "pack.yaml").symlink_to(tmp_path / "elsewhere.yaml")

    with pytest.raises(PackError, match="a real folder and a real file"):
        load_pack(folder)


_VALUES = {"limit": 5, "ratio": 0.5, "on": True, "shop": "north", "tags": ["a", "b"]}


@pytest.mark.parametrize(
    ("value", "filled"),
    [
        ("${limit}", 5),
        ("${on}", True),
        ("${tags}", ["a", "b"]),
        ("shop ${shop} over ${limit}/${ratio} is ${on}", "shop north over 5/0.5 is true"),
        ({"a": [{"b": "${shop}"}, 7, None]}, {"a": [{"b": "north"}, 7, None]}),
        ("$${shop} and $${", "${shop} and ${"),
        ("$${", "${"),
        ("cost $5 for {{ vars.shop }}", "cost $5 for {{ vars.shop }}"),
        ("plain", "plain"),
    ],
)
def test_fill_puts_each_value_in_place(value: Any, filled: Any) -> None:
    assert fill(value, _VALUES) == filled


@pytest.mark.parametrize(("orgs", "filled"), [(["acme", "zoo"], True), (["zoo"], False)])
def test_an_org_parameter_is_one_of_the_installs_orgs(
    tmp_path: Path, orgs: list[str], filled: bool
) -> None:
    folder = _bakery(tmp_path, parameters={"owner": {"type": "org", "description": "Whose."}})
    text = "name: warm\nwhose: ${owner}\ntable: ${data_database}.ovens"
    _write("rules/warm.yaml", text)(folder)
    pack = load_pack(folder)

    if not filled:
        with pytest.raises(PackError, match="'owner' names 'acme', which isn't an org"):
            pack.filled({"owner": "acme"}, orgs=orgs, database="lake")
        return
    items = pack.filled({"owner": "acme"}, orgs=orgs, database="lake")
    warm = next(item.doc for item in items if item.name == "warm")
    assert (warm["whose"], warm["table"]) == ("acme", "lake.ovens")


def test_a_filled_value_is_never_read_again() -> None:
    assert fill("${a} ${a}", {"a": "${b}", "b": "x"}) == "${b} ${b}"


@pytest.mark.parametrize("value", ["${missing}", "x ${missing}", "${}", "${limit", "x ${tags}"])
def test_fill_refuses_what_it_cannot_fill(value: str) -> None:
    with pytest.raises(ValueError, match="placeholder"):
        fill(value, _VALUES)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({"hot": 9}, {"hot": 9, "shop": "north"}),
        ({"hot": 9, "shop": "south"}, {"hot": 9, "shop": "south"}),
        ({}, "parameter 'hot' has no default"),
        ({"hot": True}, "True is not of type integer"),
        ({"hot": "9"}, "'9' is not of type integer"),
        ({"hot": 9, "cold": 1}, "it has no parameter 'cold'"),
        ({"hot": 9, "ratio": float("nan")}, "nan is not of type number"),
        ({"hot": 9, "ratio": float("inf")}, "inf is not of type number"),
        ({"hot": 9, "key": "vault:kv/x#y"}, {"hot": 9, "shop": "north", "key": "vault:kv/x#y"}),
        ({"hot": 9, "key": "hunter2"}, "it takes a reference to a secret"),
        ({"hot": 9, "shop": "a\x85b"}, "parameter 'shop'"),
        ({"hot": 9, "keys": ["env:A", "vault:kv/x#y"]}, {"hot": 9, "shop": "north"}),
        ({"hot": 9, "keys": ["env:A", "hunter2"]}, "it takes a reference to a secret"),
    ],
)
def test_parameters_take_the_given_value_then_the_default(
    tmp_path: Path, given: dict[str, Any], expected: dict[str, Any] | str
) -> None:
    pack = load_pack(
        _bakery(
            tmp_path,
            parameters={
                "hot": {"type": "integer", "description": "Degrees."},
                "shop": {"type": "string", "description": "Which shop.", "default": "north"},
                "ratio": {"type": "number", "description": "A share.", "default": 0.5},
                "key": {
                    "type": "string",
                    "description": "The shop's key.",
                    "secret": True,
                    "default": "env:SHOP_KEY",
                },
                "keys": {
                    "type": "list",
                    "description": "Every till's key.",
                    "secret": True,
                    "default": [],
                },
            },
        )
    )

    if isinstance(expected, dict):
        defaults = {"ratio": 0.5, "key": "env:SHOP_KEY", "keys": given.get("keys", [])}
        assert pack.values(given) == {**defaults, **expected}
        return
    with pytest.raises(PackError) as refused:
        pack.values(given)
    assert expected in str(refused.value)
    assert "hunter2" not in str(refused.value)
