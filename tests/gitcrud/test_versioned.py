#  Project:      dfe-engine
#  File:         tests/gitcrud/test_versioned.py
#  Purpose:      list_versions over a real local gitops repo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The version list of a versioned artifact, against a real local git repo (no mocks)."""

import pytest

from dfe_engine.gitcrud import GitCrud, ResourceClass, ResourceClassRegistry, list_versions
from dfe_engine.gitops.repo import GitopsRepo


@pytest.fixture
def crud(tmp_path) -> GitCrud:
    repo = GitopsRepo(local_path=str(tmp_path / "deploy"), push=False)
    registry = ResourceClassRegistry(
        [
            ResourceClass("rules", "rules", rbac_prefix="rules", versioned=True),
            # helmvars is versioned=False (the default): a pure dial class
            ResourceClass("helmvars", "values", rbac_prefix="helmvars"),
        ]
    )
    return GitCrud(repo, registry)


def _envelope(*versions: int) -> dict:
    return {
        "current": max(versions),
        "status": "published",
        "versions": {v: {"by": "kaz", "spec": {"sql": f"SELECT {v}"}} for v in versions},
    }


def test_versions_list_in_ascending_order(crud):
    crud.put("rules", "brute-force", _envelope(10, 2, 1), "kaz")

    assert list_versions(crud, "rules", "brute-force") == [1, 2, 10]


def test_a_missing_artifact_has_no_versions(crud):
    assert list_versions(crud, "rules", "never-written") == []


def test_a_draft_only_artifact_has_no_versions(crud):
    crud.put("rules", "r", {"current": None, "status": "draft", "draft": {"sql": "a"}}, "kaz")

    assert list_versions(crud, "rules", "r") == []


def test_an_unversioned_class_is_refused(crud):
    crud.put("helmvars", "receiver", {"replicas": 2}, "kaz")

    with pytest.raises(ValueError, match="not versioned"):
        list_versions(crud, "helmvars", "receiver")


@pytest.mark.parametrize(
    "versions", [{"1.0.0": {"spec": {}}}, [1, 2], "12"], ids=["semver", "list", "string"]
)
def test_a_self_managed_envelope_is_refused(crud, versions):
    """A semver-keyed envelope belongs to its own model, not the integer lifecycle."""
    crud.put("rules", "r", {"versions": versions}, "kaz")

    with pytest.raises(ValueError, match="self-managed"):
        list_versions(crud, "rules", "r")
