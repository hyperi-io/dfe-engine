#  Project:      dfe-engine
#  File:         tests/gitcrud/test_registry.py
#  Purpose:      Tests for the Governed Ops resource-class registry
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for ResourceClass + the registry."""

from __future__ import annotations

import pytest

from dfe_engine.appmgmt.contract import RefusedConfigError
from dfe_engine.gitcrud import (
    ResourceClass,
    UnknownResourceClassError,
    default_registry,
)
from tests.support.feed_world import tuning


def test_default_registry_classes_are_the_rbac_prefixes():
    # deploy-repo scope: helmvars + governance + library + source (the first
    # datamodel class to land. The rest arrive with multi-repo) + schema (the
    # derived column selections those sources name) + the hunt and rule classes
    # the hunt runner git-syncs + rule feeds and their groups
    assert default_registry().classes() == [
        "feeds",
        "governance",
        "helmvars",
        "hunt",
        "library",
        "packs",
        "rule",
        "rule_groups",
        "schema",
        "source",
    ]


def test_hunt_classes_are_registered_at_the_paths_the_runner_syncs():
    reg = default_registry()
    hunts, rules = reg.get("hunts"), reg.get("rules")
    assert (hunts.directory, rules.directory) == ("config/hunts", "config/rules")
    assert (hunts.versioned, rules.versioned) == (False, False)
    assert hunts.action("write") == "hunt:write"
    assert rules.action("write") == "rule:write"


def test_library_class_registered():
    cls = default_registry().get("library")
    assert cls.directory == "config/library"
    assert cls.rbac_prefix == "library"
    assert cls.versioned is True
    assert cls.action("write") == "library:write"


def test_sources_class_registered():
    cls = default_registry().get("sources")
    assert cls.directory == "config/sources"
    assert cls.rbac_prefix == "source"
    assert cls.versioned is True
    assert cls.action("write") == "source:write"


def test_default_registry_governance_types_share_the_class_prefix():
    reg = default_registry()
    for type_name in ("accounts", "groups", "roles", "actions", "policies"):
        assert reg.get(type_name).rbac_prefix == "governance"
        assert reg.get(type_name).action("write") == "governance:write"


def test_helmvars_type_is_present():
    assert default_registry().get("helmvars").directory == "values"


def test_get_unknown_class_raises():
    with pytest.raises(UnknownResourceClassError):
        default_registry().get("nope")


def test_action_string_uses_rbac_prefix():
    cls = ResourceClass("helmvars", "values", rbac_prefix="helmvars")
    assert cls.action("write") == "helmvars:write"
    assert cls.action("read") == "helmvars:read"


def test_action_string_defaults_prefix_to_name():
    cls = ResourceClass("hunts", "hunts")
    assert cls.action("write") == "hunts:write"


def test_gov_settings_class_registered():
    reg = default_registry()
    cls = reg.get("gov_settings")
    assert cls.directory == "governance/settings"
    assert cls.rbac_prefix == "governance"
    assert cls.versioned is False


_FEED = {"type": "sigma", "from": "git", "location": "https://rules.example/core"}
_ITEM = {"id": "one", "body": "title: x", "path": "one.yml"}


@pytest.mark.parametrize(
    ("cls", "name", "doc", "at"),
    [
        ("feeds", "core", _FEED, None),
        ("feeds", "core", {"type": "sigma"}, "location"),
        ("feeds", "core", _FEED | {"every": "1s"}, "every"),
        ("rule_groups", "night", {"feed": "core"}, None),
        ("rule_groups", "night", {"feed": "core", "surprise": 1}, "surprise"),
        ("rule_tunings", "backup", tuning("backup"), None),
        ("rule_tunings", "backup", {"title": "x"}, "logsource"),
        ("rule_tunings", "_fetch", {"title": "x"}, "logsource"),
        ("rule_choices", "core/one", {"off": True}, None),
        ("rule_choices", "core/one", {"sources": {"wef": {"acme": {"limit": -1}}}}, "sources"),
        ("rule_choices", "core/one", {}, "core/one"),
        ("rule_choices", "core/one", {"sources": {"wef": {}}}, "core/one"),
        ("catalogue", "core/one", _ITEM, None),
        ("catalogue", "core/one", {"id": "one"}, "body"),
        ("catalogue", "core/_fetch", {"revision": "abc"}, None),
    ],
)
def test_a_feed_document_no_route_would_write_is_refused(cls, name, doc, at):
    check = default_registry().get(cls).check
    assert check is not None
    if at is None:
        check(name, doc)
        return
    with pytest.raises(RefusedConfigError) as refused:
        check(name, doc)
    assert any(path.startswith(at) for path in refused.value.paths)


def test_a_refused_feed_never_repeats_what_its_location_holds():
    check = default_registry().get("feeds").check
    assert check is not None

    with pytest.raises(RefusedConfigError) as refused:
        check("core", _FEED | {"location": ["https://me:hunter2@rules.example"]})

    assert "hunter2" not in str(refused.value)
