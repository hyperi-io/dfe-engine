#  Project:      dfe-engine
#  File:         tests/unit/test_packs/test_record.py
#  Purpose:      What an install record holds, and how an edit of an object is told
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""An object is edited when its content differs, whatever order its keys are in."""

from typing import Any

import pytest
from pydantic import ValidationError

from dfe_engine.packs.record import (
    InstallRecord,
    content_hash,
    differing_paths,
    shared_objects,
)

pytestmark = pytest.mark.unit

_OWNED = {"kind": "rules", "id": "cold", "hash": "0" * 64}
_RECORD: dict[str, Any] = {
    "name": "bakery",
    "version": "1.0.0",
    "orgs": ["acme"],
    "objects": [_OWNED],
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
