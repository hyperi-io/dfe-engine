"""A registry's directory save and delete wait for the write lock on the file's directory."""

from threading import Event, Thread
from typing import Any

import pytest
from scalo.config import DirectoryConfigStore

from dfe_engine.hunts.hunt_config_registry import HuntConfigRegistry, HuntExistsError
from dfe_engine.hunts.rule_registry import RuleExistsError, RuleRegistry
from dfe_engine.source.registry import SourceChangedError, SourceRegistry

# registry, its directory argument, and what its save and delete primitives take
REGISTRIES: dict[str, tuple[Any, str, dict[str, Any], dict[str, Any]]] = {
    "hunt": (
        HuntConfigRegistry,
        "hunts_directory",
        {"created_by": None},
        {"created_by": None, "expected": None},
    ),
    "rule": (
        RuleRegistry,
        "rules_directory",
        {"created_by": None, "create_only": False, "expected": None},
        {"created_by": None, "expected": None},
    ),
    "source": (
        SourceRegistry,
        "sources_directory",
        {"created_by": None, "message": "save"},
        {"created_by": None, "message": "delete"},
    ),
}


@pytest.mark.parametrize("write", ["save", "delete"])
@pytest.mark.parametrize("kind", REGISTRIES)
def test_a_directory_write_waits_for_the_write_lock(tmp_path, kind, write):
    registry_class, directory, save_args, delete_args = REGISTRIES[kind]
    registry = registry_class(**{directory: tmp_path})
    path = tmp_path / "fw.yaml"
    path.write_text("kind: before\n")

    def act():
        if write == "save":
            registry._put_raw("fw", {"kind": "after"}, **save_args)
        else:
            registry._delete_raw("fw", **delete_args)

    started = Event()
    worker = Thread(target=lambda: (started.set(), act()), daemon=True)
    with DirectoryConfigStore._write_lock(path):
        worker.start()
        assert started.wait(10)
        worker.join(0.5)
        assert worker.is_alive()
        assert path.read_text() == "kind: before\n"
    worker.join(10)
    assert not worker.is_alive()

    left = path.read_text() if path.exists() else None
    assert left == ("kind: after\n" if write == "save" else None)


@pytest.mark.parametrize(
    ("kind", "taken"), [("hunt", HuntExistsError), ("rule", RuleExistsError)], ids=["hunt", "rule"]
)
def test_a_create_never_replaces_a_file_made_while_it_waited(tmp_path, kind, taken):
    registry_class, directory, save_args, _ = REGISTRIES[kind]
    registry = registry_class(**{directory: tmp_path})
    path = tmp_path / "fw.yaml"
    raised: list[Exception] = []

    def create():
        try:
            registry._put_raw("fw", {"kind": "after"}, **save_args | {"create_only": True})
        except taken as exc:
            raised.append(exc)

    worker = Thread(target=create, daemon=True)
    with DirectoryConfigStore._write_lock(path):
        worker.start()
        worker.join(0.5)
        assert worker.is_alive()
        path.write_text("kind: another engine's\n")
    worker.join(10)

    assert len(raised) == 1
    assert path.read_text() == "kind: another engine's\n"


def test_a_source_delete_compares_with_the_file_and_not_the_cache(tmp_path):
    def delete():
        return registry._delete_raw("fw", created_by=None, message="delete", expect=read)

    (tmp_path / "fw.yaml").write_text("source: fw\nexternal: {}\ndescription: first\n")
    registry = SourceRegistry(sources_directory=tmp_path)
    read = registry.get_source("fw")
    (tmp_path / "fw.yaml").write_text("source: fw\nexternal: {}\ndescription: newer\n")

    with pytest.raises(SourceChangedError):
        delete()
    assert "newer" in (tmp_path / "fw.yaml").read_text()

    read = registry.get_source("fw")
    assert delete() is True
    assert delete() is False
