#  Project:      dfe-engine
#  File:         tests/unit/test_packs/test_record.py
#  Purpose:      What an install record holds, and how an edit of an object is told
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""An object is edited when its content differs, whatever order its keys are in."""

import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dfe_engine.gitcrud.engine import GitCrud, UnreadableResourceError
from dfe_engine.gitcrud.registry import default_registry
from dfe_engine.gitops.repo import GitopsRepo
from dfe_engine.packs.orgs import _names_org
from dfe_engine.packs.record import (
    InstallRecord,
    content_hash,
    differing_paths,
    scan_records,
    shared_objects,
)
from tests.support.producer_contract import in_ci

pytestmark = pytest.mark.unit

_OWNED = {"kind": "rules", "id": "cold", "hash": "0" * 64}
_RECORD: dict[str, Any] = {
    "name": "bakery",
    "version": "1.0.0",
    "orgs": ["acme"],
    "objects": [_OWNED],
    "console": [],
    "lost_sources": [],
}


@pytest.mark.parametrize(
    ("mine", "theirs", "differs"),
    [
        ({"a": 1, "b": {"c": 2}}, {"b": {"c": 2}, "a": 1}, ()),
        ({"a": 1}, {"a": True}, ("a",)),
        ({"a": 1}, {"a": 1.0}, ("a",)),
        ({"a": []}, {}, ("a",)),
        ({"a": {}}, {"a": []}, ("a",)),
        ({"a": None}, {}, ("a",)),
        ({"a": [1, 2]}, {"a": [1, 3, 4]}, ("a[1]", "a[2]")),
        ({"a": {"b": [{"c": 1}]}}, {"a": {"b": [{"c": 2}]}}, ("a.b[0].c",)),
        ({"a.b": 1}, {"a": {"b": 1}}, ("a.b",)),
        ({"meta": {"at": "x"}}, {}, ()),
        ({"meta": {"at": "x", "by": "me"}}, {"meta": {"at": "y"}}, ("meta.by",)),
    ],
)
def test_two_docs_differ_where_their_content_does(
    mine: dict[str, Any], theirs: dict[str, Any], differs: tuple[str, ...]
) -> None:
    engine_paths = ("meta.at",)

    assert differing_paths(mine, theirs, engine_paths) == differs
    same = content_hash(mine, engine_paths) == content_hash(theirs, engine_paths)
    assert same is (differs == ())


@pytest.mark.parametrize(
    "changes",
    [
        {"objects": []},
        {"objects": [_OWNED, _OWNED]},
        {"objects": [{**_OWNED, "kind": "ovens"}]},
        {"objects": [{**_OWNED, "hash": "abc"}]},
        {"objects": [{**_OWNED, "id": ""}]},
        {"colour": "red"},
        {"objects": [_OWNED, {**_OWNED, "kind": "console/dashboards"}]},
        {"console": [{"kind": "console/dashboards", "id": "cold", "doc": {}}]},
    ],
    ids=[
        "none",
        "twice",
        "unknown-kind",
        "short-hash",
        "no-name",
        "unknown-key",
        "content-cut-off",
        "content-unlisted",
    ],
)
def test_a_record_that_could_lose_an_object_is_refused(changes: dict[str, Any]) -> None:
    assert InstallRecord.model_validate(_RECORD).to_doc()["objects"] == [_OWNED]

    with pytest.raises(ValidationError):
        InstallRecord.model_validate({**_RECORD, **changes})


@pytest.mark.parametrize("cut", ["console", "lost_sources"])
def test_a_record_cut_off_before_its_end_is_refused(cut: str) -> None:
    held = {key: value for key, value in _RECORD.items() if key != cut}

    with pytest.raises(ValidationError):
        InstallRecord.model_validate(held)


def test_a_packs_directory_that_cant_be_listed_is_not_no_packs(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        stop = pytest.fail if in_ci() else pytest.skip
        stop("root lists a directory of any mode")
    repo = GitopsRepo(local_path=str(tmp_path / "repo"), push=False)
    repo.ensure()
    crud = GitCrud(repo, default_registry())
    crud.put("packs", "bakery", _RECORD, "test")
    directory = crud.repo_path / "packs"
    directory.chmod(0o000)
    try:
        with pytest.raises(UnreadableResourceError):
            scan_records(crud)
    finally:
        directory.chmod(0o755)


@pytest.mark.parametrize(
    ("cls_name", "text", "named"),
    [
        ("packs", "orgs: [acme]", True),
        ("packs", "orgs: [other]", False),
        ("packs", "name: acme", False),
        ("packs", "orgs: 5", True),
        ("packs", "orgs: [acme, oth", True),
        ("packs", "orgs: [acme-two, oth", False),
        ("rule_choices", "orgs: [acme, oth", True),
    ],
    ids=[
        "its-org",
        "another-org",
        "no-orgs",
        "orgs-not-a-list",
        "unread",
        "unread-longer-name",
        "unread-choice",
    ],
)
def test_a_file_in_review_that_cant_be_read_may_name_any_org_in_its_text(
    cls_name: str, text: str, named: bool
) -> None:
    assert _names_org(cls_name, text, "acme") is named


def test_a_feed_or_group_two_packs_wrote_is_named_and_a_dashboard_is_not() -> None:
    kinds = ("sources", "feeds", "rule_groups", "console/dashboards", "helmvars")
    objects = [{**_OWNED, "kind": kind, "id": "Core"} for kind in kinds]
    console = [{"kind": "console/dashboards", "id": "Core", "doc": {}}]
    records = {
        name: InstallRecord.model_validate(
            {**_RECORD, "name": name, "objects": objects, "console": console}
        )
        for name in ("bakery", "cafe")
    }

    shared = shared_objects(records)

    assert [line.partition(" ")[0] for line in shared] == [
        "feeds/core",
        "rule_groups/core",
        "sources/core",
    ]
