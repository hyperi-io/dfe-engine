#  Project:      dfe-engine
#  File:         tests/gitcrud/test_engine.py
#  Purpose:      Tests for the generic YAML-in-git CRUD engine
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for GitCrud over a real local dulwich repo (no mocks)."""

import os

import pytest

from dfe_engine.derived_files import Unreadable
from dfe_engine.gitcrud import (
    ConcurrencyConflictError,
    GitCrud,
    Layout,
    ResourceClass,
    ResourceClassRegistry,
    ResourceNotFoundError,
    flatten,
)
from dfe_engine.gitcrud.commit_policy import CommitPolicyError
from dfe_engine.gitcrud.engine import UnreadableResourceError
from dfe_engine.gitops.repo import GitopsPathEscapeError, GitopsRepo
from tests.support.producer_contract import in_ci


@pytest.fixture
def crud(tmp_path):
    """GitCrud over a fresh local (no-remote) git repo."""
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    registry = ResourceClassRegistry(
        [
            ResourceClass("helmvars", "values", rbac_prefix="helmvars"),
            ResourceClass("governance", "governance", rbac_prefix="governance"),
        ]
    )
    return GitCrud(repo, registry)


def test_flatten_produces_dot_paths():
    doc = {
        "deploy": {"service": "receiver"},
        "config": {"kafka": {"brokers": "b:9092"}},
        "replicaCount": 1,
        "topics": ["a", "b"],
    }
    flat = flatten(doc)
    assert flat["config.kafka.brokers"] == "b:9092"
    assert flat["replicaCount"] == 1
    assert flat["deploy.service"] == "receiver"
    assert flat["topics[0]"] == "a"
    assert flat["topics[1]"] == "b"


@pytest.mark.parametrize("bad", ["../escape", "..", "a/b", "with\nnewline", "a..b"])
def test_write_rejects_unsafe_name(crud, bad):
    # defence in depth: an unsafe resource name must be refused at the engine
    # chokepoint (_rel) before it reaches the file path OR the commit subject.
    with pytest.raises(CommitPolicyError):
        crud.put("helmvars", bad, {"a": 1}, actor="alice")
    # nothing was written to the tree
    assert crud.list("helmvars") == []


def test_get_rejects_unsafe_name(crud):
    with pytest.raises(CommitPolicyError):
        crud.get("helmvars", "../../etc/passwd")


def test_put_then_get_round_trips_and_commits(crud):
    res = crud.put(
        "helmvars",
        "receiver-default",
        {"deploy": {"service": "receiver"}, "replicaCount": 1},
        actor="alice",
    )
    assert res.changed is True
    assert res.commit_sha
    doc = crud.get("helmvars", "receiver-default")
    assert doc["replicaCount"] == 1
    assert doc["deploy"]["service"] == "receiver"


def test_set_key_creates_intermediates_and_commits(crud):
    res = crud.set_key("helmvars", "receiver-default", "replicaCount", 3, actor="bob")
    assert res.changed is True
    assert res.commit_sha
    # nested path that did not exist before -> intermediates created
    crud.set_key("helmvars", "receiver-default", "keda.maxReplicas", 10, actor="bob")
    doc = crud.get("helmvars", "receiver-default")
    assert doc["replicaCount"] == 3
    assert doc["keda"]["maxReplicas"] == 10


def test_delete_key_reverts(crud):
    crud.set_key("helmvars", "receiver-default", "replicaCount", 3, actor="bob")
    crud.delete_key("helmvars", "receiver-default", "replicaCount", actor="bob")
    doc = crud.get("helmvars", "receiver-default")
    assert "replicaCount" not in doc


def test_list_returns_names(crud):
    crud.put("helmvars", "receiver-default", {"a": 1}, actor="x")
    crud.put("helmvars", "loader-default", {"a": 1}, actor="x")
    crud.put("governance", "role-admin", {"a": 1}, actor="x")
    assert crud.list("helmvars") == ["loader-default", "receiver-default"]
    assert crud.list("governance") == ["role-admin"]


def test_list_empty_class_is_empty(crud):
    assert crud.list("governance") == []


def _doc(_name: str, doc: dict) -> dict:
    return doc


@pytest.mark.parametrize(
    ("held", "layout", "nested", "file", "sealed"),
    [
        ("a", Layout.FILE, False, "kept/a.yaml", "kept"),
        ("sub/a", Layout.FILE, True, "kept/sub/a.yaml", "kept/sub"),
        ("a", Layout.BUNDLE, False, "kept/a/manifest.yaml", "kept/a"),
    ],
    ids=["the class directory", "a nested folder", "a bundle"],
)
def test_a_directory_that_cannot_be_listed_is_not_read_as_empty(
    tmp_path, held, layout, nested, file, sealed
):
    if os.geteuid() == 0:
        stop = pytest.fail if in_ci() else pytest.skip
        stop("root lists a directory of any mode")
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    repo.ensure()
    registry = ResourceClassRegistry(
        [ResourceClass("kept", "kept", rbac_prefix="kept", layout=layout, nested=nested)]
    )
    crud = GitCrud(repo, registry)
    (repo.path / file).parent.mkdir(parents=True)
    (repo.path / file).write_text("a: 1\n", encoding="utf-8")
    assert crud.list("kept") == [held]

    (repo.path / sealed).chmod(0o000)
    try:
        with pytest.raises(UnreadableResourceError, match="kept"):
            crud.list("kept")
        with pytest.raises(UnreadableResourceError, match="kept"):
            crud.derived("kept", [held], _doc)
    finally:
        (repo.path / sealed).chmod(0o755)


def test_vars_flattens_a_resource(crud):
    crud.put(
        "helmvars",
        "receiver-default",
        {"config": {"kafka": {"brokers": "b:9092"}}},
        actor="x",
    )
    assert crud.vars("helmvars", "receiver-default")["config.kafka.brokers"] == "b:9092"


def test_get_missing_raises(crud):
    with pytest.raises(ResourceNotFoundError):
        crud.get("helmvars", "nope")


@pytest.fixture
def linked(crud, tmp_path):
    """A checkout holding a resource linked outside it, one linked inside, and the outside file."""
    crud.put("helmvars", "real", {"a": 1}, actor="x")
    outside = tmp_path / "engine-volume.yaml"
    outside.write_text("secret: hunter2\n")
    values = crud.repo_path / "values"
    (values / "leak.yaml").symlink_to(outside)
    (values / "alias.yaml").symlink_to(values / "real.yaml")
    return crud, outside


def test_a_resource_linked_outside_the_checkout_is_never_read(linked):
    crud, _ = linked

    assert crud.list("helmvars") == ["alias", "leak", "real"]
    assert crud.get("helmvars", "alias") == {"a": 1}
    with pytest.raises(UnreadableResourceError):
        crud.get("helmvars", "leak")


@pytest.mark.parametrize("fault", ["- a\n", "[]\n", "false\n", "0\n", "no-target", "not-readable"])
def test_a_resource_that_is_there_and_cant_be_read_is_never_missing(crud, monkeypatch, fault):
    path = crud.repo_path / "values" / "torn.yaml"
    crud.put("helmvars", "torn", {"a": 1}, actor="x")
    if fault.endswith("\n"):
        path.write_text(fault, encoding="utf-8")
    elif fault == "no-target":
        path.unlink()
        path.symlink_to("nowhere")
    else:

        def refused(_path):
            raise PermissionError("not yours")

        monkeypatch.setattr("dfe_engine.gitcrud.engine.yaml_load_scoped", refused)

    assert crud.list("helmvars") == ["torn"]
    with pytest.raises(UnreadableResourceError):
        crud.get("helmvars", "torn")
    if fault.endswith("\n"):
        assert isinstance(crud.derived("helmvars", ["torn"], _doc)["torn"], Unreadable)
    assert crud.delete("helmvars", "torn", actor="x").changed
    assert crud.list("helmvars") == []


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(lambda c: c.put("helmvars", "leak", {"b": 2}, actor="x"), id="put"),
        pytest.param(lambda c: c.set_key("helmvars", "leak", "b", 2, actor="x"), id="set_key"),
    ],
)
def test_a_write_replaces_a_link_rather_than_writing_through_it(linked, write):
    crud, outside = linked

    write(crud)

    assert outside.read_text() == "secret: hunter2\n"
    assert not (crud.repo_path / "values" / "leak.yaml").is_symlink()
    assert crud.get("helmvars", "leak") == {"b": 2}


def test_a_write_under_a_directory_linked_outside_is_refused(crud, tmp_path):
    outside = tmp_path / "engine-dir"
    outside.mkdir()
    (crud.repo_path / "governance").symlink_to(outside, target_is_directory=True)

    with pytest.raises(GitopsPathEscapeError):
        crud.put("governance", "role-admin", {"a": 1}, actor="x")
    assert list(outside.iterdir()) == []


def test_delete_removes_resource(crud):
    crud.put("helmvars", "receiver-default", {"a": 1}, actor="x")
    res = crud.delete("helmvars", "receiver-default", actor="x")
    assert res.changed
    assert crud.list("helmvars") == []
    with pytest.raises(ResourceNotFoundError):
        crud.get("helmvars", "receiver-default")


def test_delete_honours_a_base_revision(crud):
    # Removing a resource somebody edited since you read it destroys their change
    # as thoroughly as overwriting it, so delete takes the same guard a put does.
    crud.put("helmvars", "receiver-default", {"a": 1}, actor="x")
    stale = crud.head_revision()
    crud.put("helmvars", "loader-default", {"a": 1}, actor="x")

    with pytest.raises(ConcurrencyConflictError) as caught:
        crud.delete("helmvars", "receiver-default", actor="x", base_revision=stale)
    assert caught.value.head == crud.head_revision()
    assert crud.get("helmvars", "receiver-default") == {"a": 1}

    res = crud.delete("helmvars", "receiver-default", actor="x", base_revision=crud.head_revision())
    assert res.changed


def test_a_virgin_repo_cannot_be_guarded(crud):
    # There is no revision to be stale against before the first commit, so the
    # very first write lands whatever base revision the caller claims. A fresh
    # install hits this, so it must not surface as a spurious conflict.
    assert crud.head_revision() is None
    res = crud.put("helmvars", "receiver-default", {"a": 1}, actor="x", base_revision="0" * 40)
    assert res.changed


def test_delete_without_a_base_revision_is_unguarded(crud):
    crud.put("helmvars", "receiver-default", {"a": 1}, actor="x")
    crud.put("helmvars", "loader-default", {"a": 1}, actor="x")
    assert crud.delete("helmvars", "receiver-default", actor="x").changed


def test_unchanged_put_does_not_commit(crud):
    crud.put("helmvars", "receiver-default", {"a": 1}, actor="x")
    again = crud.put("helmvars", "receiver-default", {"a": 1}, actor="x")
    assert again.changed is False
