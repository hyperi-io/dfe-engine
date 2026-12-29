"""The engine's folder tree beside scalo's Page."""

from pydantic import BaseModel

from dfe_engine.api.conventions import PathTree


class _Row(BaseModel):
    name: str


def test_path_tree_nests_rows_by_path_segment():
    tree = PathTree[_Row].from_paths([_Row(name="a/x"), _Row(name="b/c/y")], path=lambda r: r.name)

    assert tree.children["a"].items[0].name == "a/x"
    assert tree.children["b"].children["c"].items[0].name == "b/c/y"


def test_path_tree_reads_a_node_with_items_only():
    tree = PathTree[_Row].model_validate({"items": [{"name": "only"}], "children": {}})

    assert tree.items[0].name == "only"
