#  Project:      dfe-engine
#  File:         tests/gitcrud/test_concurrency.py
#  Purpose:      Tests for put_many (atomic) + optimistic concurrency
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Atomic multi-resource commits + version-token concurrency (real local repo)."""

from __future__ import annotations

import pytest

from dfe_engine.gitcrud import (
    ConcurrencyConflictError,
    DeployRepoBusyError,
    GitCrud,
    Layout,
    ResourceClass,
    ResourceClassRegistry,
)
from dfe_engine.gitops.repo import GitopsRepo
from tests.support.held_clone import hold


@pytest.fixture
def crud(tmp_path):
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    registry = ResourceClassRegistry(
        [
            ResourceClass("helmvars", "values", rbac_prefix="helmvars"),
            ResourceClass("blobs", "config/blobs", rbac_prefix="blobs", layout=Layout.BUNDLE),
        ]
    )
    return GitCrud(repo, registry)


def test_put_many_is_one_commit(crud):
    res = crud.put_many(
        [
            ("helmvars", "receiver-default", {"replicaCount": 3}),
            ("helmvars", "loader-default", {"replicaCount": 2}),
        ],
        actor="alice",
        message="action(scale): bump receiver+loader",
    )
    assert res.changed is True
    assert res.commit_sha
    # both landed in the SAME commit
    assert crud.get("helmvars", "receiver-default")["replicaCount"] == 3
    assert crud.get("helmvars", "loader-default")["replicaCount"] == 2
    assert len(res.files) == 2


def test_put_many_leaves_a_bundle_to_its_own_delete(crud):
    crud.put_bundle("blobs", "logo", {"name": "logo"}, actor="alice")
    before = crud.head_revision()

    with pytest.raises(ValueError, match="blobs/logo"):
        crud.put_many([], "alice", "chore(x): tidy", deletions=[("blobs", "logo")])

    assert crud.head_revision() == before


def test_head_revision_advances_on_write(crud):
    assert crud.head_revision() is None  # empty repo
    crud.put("helmvars", "a", {"x": 1}, actor="x")
    r1 = crud.head_revision()
    assert r1
    crud.put("helmvars", "a", {"x": 2}, actor="x")
    r2 = crud.head_revision()
    assert r2 is not None
    assert r2 != r1


def test_put_with_current_base_revision_succeeds(crud):
    crud.put("helmvars", "a", {"x": 1}, actor="x")
    _doc, rev = crud.get_with_revision("helmvars", "a")
    res = crud.put("helmvars", "a", {"x": 2}, actor="x", base_revision=rev)
    assert res.changed is True


@pytest.mark.parametrize(
    ("cls", "name", "theirs", "write"),
    [
        pytest.param(
            "helmvars",
            "a",
            {"x": 99},
            lambda crud, rev: crud.put("helmvars", "a", {"x": 2}, "alice", base_revision=rev),
            id="put",
        ),
        pytest.param(
            "helmvars",
            "a",
            {"x": 99},
            lambda crud, rev: crud.set_key("helmvars", "a", "x", 2, "alice", base_revision=rev),
            id="set_key",
        ),
        pytest.param(
            "blobs",
            "b",
            {"x": 99},
            lambda crud, rev: crud.put_bundle("blobs", "b", {"x": 2}, "alice", base_revision=rev),
            id="put_bundle",
        ),
        pytest.param(
            "helmvars",
            "a",
            {"x": 99},
            lambda crud, rev: crud.delete("helmvars", "a", "alice", base_revision=rev),
            id="delete",
        ),
        pytest.param(
            "helmvars",
            "a",
            None,
            lambda crud, rev: crud.delete("helmvars", "a", "alice", base_revision=rev),
            id="delete_of_a_resource_already_gone",
        ),
    ],
)
def test_a_write_with_a_stale_base_revision_conflicts(crud, cls, name, theirs, write):
    crud.put("helmvars", "a", {"x": 1}, actor="alice")
    crud.put_bundle("blobs", "b", {"x": 1}, actor="alice")
    stale = crud.head_revision()
    if theirs is None:
        crud.delete(cls, name, actor="bob")
    elif cls == "blobs":
        crud.put_bundle(cls, name, theirs, actor="bob")
    else:
        crud.put(cls, name, theirs, actor="bob")
    head = crud.head_revision()

    with pytest.raises(ConcurrencyConflictError) as ei:
        write(crud, stale)

    assert ei.value.current == (theirs or {})
    assert ei.value.head == head
    assert crud.head_revision() == head


def test_a_write_on_head_retries_once_another_write_moves_it(crud):
    crud.put("helmvars", "a", {"x": 1}, actor="x")
    stale = crud.head_revision()
    crud.put("helmvars", "b", {"y": 1}, actor="y")
    bases: list[str | None] = []

    def attempt():
        base = stale if not bases else crud.head_revision()
        bases.append(base)
        return crud.set_key("helmvars", "a", "x", 2, "z", base_revision=base)

    crud.retry_on_conflict(attempt)

    assert len(bases) == 2
    assert crud.get("helmvars", "a") == {"x": 2}
    assert crud.get("helmvars", "b") == {"y": 1}


def _set_key(crud):
    crud.set_key("helmvars", "a", "y", 2, "z")


def _delete_key(crud):
    crud.delete_key("helmvars", "a", "y", "z")


def _get_then_put(crud):
    crud.put("helmvars", "a", {**crud.get("helmvars", "a"), "y": 2}, "z")


def _batch(crud):
    with crud.batch("chore(x): several"):
        _get_then_put(crud)


@pytest.mark.parametrize(
    ("write", "stored"),
    [(_get_then_put, {"x": 1, "y": 2}), (_batch, {"x": 1, "y": 2})],
)
def test_a_write_to_a_held_clone_conflicts_then_builds_on_what_was_put_back(crud, write, stored):
    crud.put("helmvars", "a", {"x": 1, "y": 1}, actor="x")
    head = crud.head_revision()
    failed = {"values/a.yaml": "x: 9\ny: 9\n"}
    hold(crud.repo, failed)

    with pytest.raises(ConcurrencyConflictError) as conflict:
        write(crud)

    assert conflict.value.head == crud.head_revision() == head
    assert crud.get("helmvars", "a") == {"x": 1, "y": 1}

    hold(crud.repo, failed)
    crud.retry_on_conflict(lambda: write(crud))

    assert crud.get("helmvars", "a") == stored


@pytest.mark.parametrize(
    ("write", "stored"), [(_set_key, {"x": 1, "y": 2}), (_delete_key, {"x": 1})]
)
def test_a_one_key_write_to_a_held_clone_builds_on_what_was_put_back(crud, write, stored):
    crud.put("helmvars", "a", {"x": 1, "y": 1}, actor="x")
    hold(crud.repo, {"values/a.yaml": "x: 9\ny: 9\n"})

    write(crud)

    assert crud.get("helmvars", "a") == stored


def test_a_write_that_keeps_losing_gives_up_as_busy(crud):
    calls = []

    def attempt():
        calls.append(1)
        raise ConcurrencyConflictError("helmvars", "a", {}, None)

    with pytest.raises(DeployRepoBusyError):
        crud.retry_on_conflict(attempt)

    assert len(calls) == 3
