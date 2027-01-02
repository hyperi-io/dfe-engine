#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_pack_routes/test_ownership.py
#  Purpose:      Whose an object is once an operator or a second pack has touched it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What an update and a remove do with objects that are no longer as the pack wrote them."""

import contextlib
import dataclasses
import errno
import re
import shutil
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from dulwich import porcelain

from dfe_engine.api.v1 import packs as packs_api
from dfe_engine.appmgmt import instances
from dfe_engine.gitops.repo import GitopsUnavailableError
from dfe_engine.orgs.registry import OrgRegistry
from dfe_engine.packs.orgs import remove_org_from_packs
from dfe_engine.yaml_utils import yaml_dump, yaml_dump_string, yaml_load
from tests.support.feed_types import NAME
from tests.support.held_callers import caller_in_group
from tests.unit.test_api.test_pack_routes.conftest import (
    BAKERY,
    SETTINGS,
    TELCO,
    Backends,
    Bench,
    actions,
    content,
    damage,
    edit,
    manifest,
)
from tests.unit.test_hyperdx.fake_hyperdx import FakeHyperDX

pytestmark = [pytest.mark.unit, pytest.mark.requires_schemas]

HUNT = "cold-oven"
COLD = "hunts/cold-oven"
BGP = {"bgp_org": "org_a"}


def _set(bench: Bench, kind: str, name: str, **changes: Any) -> None:
    """Edit a stored object as an operator does, leaving the rest of it."""
    bench.crud.put(kind, name, {**bench.crud.get(kind, name), **changes}, "operator")


# -- Orgs ------------------------------------------------------


@pytest.mark.parametrize(
    ("narrowed", "orgs", "expected"),
    [
        pytest.param(["org_a", "org_b"], ["org_b"], ["org_b"], id="one-dropped"),
        pytest.param(["org_a"], ["org_b"], ["org_b"], id="every-org-it-had-dropped"),
        pytest.param(["org_a"], ["org_a", "org_b"], ["org_a"], id="none-added-stays-narrow"),
    ],
)
def test_an_edited_hunt_never_reads_an_org_the_install_dropped(
    bench: Bench, narrowed: list[str], orgs: list[str], expected: list[str]
) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    ids = bench.crud.get("hunts", HUNT)["customer_tenant_ids"]
    ids = {org: tenants for org, tenants in ids.items() if org in narrowed}
    _set(bench, "hunts", HUNT, customers=narrowed, customer_tenant_ids=ids, enabled=False)

    updated = bench.ok(bench.act(BAKERY, "update", {"orgs": orgs}))

    hunt = bench.crud.get("hunts", HUNT)
    assert (hunt["customers"], sorted(hunt["customer_tenant_ids"])) == (expected, expected)
    assert hunt["enabled"] is False
    assert actions(updated)[COLD] == "keep"
    assert bench.states(BAKERY)[COLD] == "edited"


@pytest.mark.parametrize(("first", "added"), [("org_a", "org_b"), ("org_b", "org_a")])
def test_an_edited_hunt_takes_the_org_an_update_adds(bench: Bench, first: str, added: str) -> None:
    bench.install(BAKERY, orgs=[first])
    _set(bench, "hunts", HUNT, enabled=False)

    bench.ok(bench.act(BAKERY, "update", {"orgs": [first, added]}))

    hunt = bench.crud.get("hunts", HUNT)
    assert (hunt["customers"], hunt["enabled"]) == (["org_a", "org_b"], False)


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param({"rules": [{"rule_name": "no-such"}]}, id="a-rule-that-went"),
        pytest.param({"global_source_table_name": "no-such"}, id="a-source-that-went"),
    ],
)
def test_a_dropped_org_comes_off_a_hunt_that_no_longer_runs(
    bench: Bench, broken: dict[str, Any]
) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    _set(bench, "hunts", HUNT, **broken)

    bench.ok(bench.act(BAKERY, "update", {"orgs": ["org_b"]}))

    assert bench.crud.get("hunts", HUNT)["customers"] == ["org_b"]


def test_a_hunt_whose_rule_went_loses_a_dropped_org_and_stays_the_packs(bench: Bench) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    bench.crud.delete("rules", "cold-oven", "operator")

    updated = bench.ok(bench.act(BAKERY, "update", {"orgs": ["org_b"]}))

    assert actions(updated)[COLD] == "keep"
    assert bench.crud.get("hunts", HUNT)["customers"] == ["org_b"]
    assert bench.states(BAKERY)[COLD] == "installed"


@pytest.mark.parametrize(
    ("body", "status", "code", "named"),
    [
        pytest.param({"orgs": ["org_b"]}, 422, "invalid_pack", "'org_a'", id="parameter-left"),
        pytest.param(
            {"orgs": ["org_b"], "parameters": {"bgp_org": "org_b"}},
            409,
            "pack_in_use",
            "'bgp-updates' is bound to org_a",
            id="edit-left",
        ),
        pytest.param({"orgs": ["org_a"]}, 200, None, "", id="kept"),
    ],
)
@pytest.mark.parametrize("settled", [True, False])
def test_an_edited_source_never_keeps_an_org_the_install_drops(
    bench: Bench, settled: bool, body: dict[str, Any], status: int, code: str | None, named: str
) -> None:
    bench.install(TELCO, orgs=["org_a", "org_b"], parameters=BGP)
    _set(bench, "sources", "bgp-updates", description="Mine now")
    if settled:
        # The pass commits the fetcher's overlay.
        bench.settle()
    before = bench.crud.head_revision()

    answer = bench.act(TELCO, "update", body)

    assert (answer.status_code, answer.json().get("code")) == (status, code), answer.text
    if code is not None:
        assert named in answer.json()["detail"]
        assert bench.crud.head_revision() == before
    assert bench.crud.get("sources", "bgp-updates")["description"] == "Mine now"


def test_an_update_that_drops_an_org_names_a_source_that_doesnt_load(bench: Bench) -> None:
    bench.install(TELCO, orgs=["org_a", "org_b"], parameters=BGP)
    _set(bench, "sources", "bgp-updates", state="no-such-state")
    before = bench.crud.head_revision()

    refused = bench.act(TELCO, "update", {"orgs": ["org_b"], "parameters": {"bgp_org": "org_b"}})

    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")
    assert refused.json()["detail"].startswith("sources/bgp-updates: state")
    assert bench.crud.head_revision() == before


def test_an_edited_source_the_pack_drops_never_keeps_an_org_that_goes(bench: Bench) -> None:
    content("sources/deliveries.yaml", match=None, external={"org": "org_b"})(bench)
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    _set(bench, "sources", "deliveries", description="Mine now")

    def dropped(folder: Path) -> None:
        (folder / "sources" / "deliveries.yaml").unlink()
        shutil.rmtree(folder / "console" / "searches")

    bench.ship(BAKERY, "1.1.0", dropped)

    refused = bench.act(BAKERY, "update", {"orgs": ["org_a"]})
    released = bench.ok(bench.act(BAKERY, "update"))

    assert (refused.status_code, refused.json()["code"]) == (409, "pack_in_use")
    assert "'deliveries' is bound to org_b" in refused.json()["detail"]
    assert actions(released)["sources/deliveries"] == "release"


_VRL = instances.instance_of("dfe-transform-vrl", "deliveries")
_PROGRAM = {"transforms": {"files": [{"name": "010_mine.vrl", "content": ".a = 1\n"}]}}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (_VRL.overlay_name, {"fileSets": _PROGRAM}),
        (_VRL.overlay_name, {"replicaCount": 4}),
        (_VRL.parked_name, {"fileSets": _PROGRAM}),
        (_VRL.overlay_name, None),
    ],
    ids=["a-program", "scaling", "parked", "damaged"],
)
def test_what_an_operator_gave_a_sources_app_keeps_the_source(
    bench: Bench, name: str, text: dict[str, Any] | None
) -> None:
    content("sources/deliveries.yaml", transform={"engine": "vrl"})(bench)
    bench.install(BAKERY)
    if text is None:
        damage(bench, f"values/{name}.yaml", "- a\n")
    else:
        bench.crud.put(
            instances.HELMVARS_CLASS, name, {**instances.initial_overlay(_VRL), **text}, "operator"
        )

    removed = bench.ok(bench.act(BAKERY, "remove"))

    assert actions(removed)["sources/deliveries"] == "release"
    assert actions(removed)["sources/oven-temps"] == "delete"


@pytest.mark.parametrize("edited", [False, True])
def test_a_removal_in_review_never_takes_a_later_edit_of_its_app(
    bench: Bench, edited: bool
) -> None:
    content("sources/deliveries.yaml", transform={"engine": "vrl"})(bench)
    bench.install(BAKERY)
    overlay = instances.initial_overlay(_VRL)
    bench.crud.put(instances.HELMVARS_CLASS, _VRL.overlay_name, overlay, "engine")
    bench.hold()
    held = bench.act(BAKERY, "remove").json()
    assert actions(held)[f"helmvars/{_VRL.overlay_name}"] == "delete"
    if edited:
        changed = {**overlay, "fileSets": _PROGRAM}
        bench.crud.put(instances.HELMVARS_CLASS, _VRL.overlay_name, changed, "operator")

    with pytest.raises(AssertionError) if edited else contextlib.nullcontext():
        bench.merge(held["review_branch"])

    assert (f"values/{_VRL.overlay_name}.yaml" in bench.files("values/")) is edited


def test_a_hunt_the_pack_drops_gains_no_org_the_update_adds(bench: Bench) -> None:
    bench.install(BAKERY, orgs=["org_a"])
    _set(bench, "hunts", HUNT, enabled=False)
    bench.ship(BAKERY, "1.1.0", lambda folder: shutil.rmtree(folder / "hunts"))

    updated = bench.ok(bench.act(BAKERY, "update", {"orgs": ["org_a", "org_b"]}))

    assert actions(updated)[COLD] == "release"
    assert bench.crud.get("hunts", HUNT)["customers"] == ["org_a"]


def _ship_group(bench: Bench) -> None:
    """Ship a rule group on a feed an operator added."""
    feed = {"type": NAME, "from": "git", "location": "https://93.184.216.34/recipes.git"}
    bench.crud.put("feeds", "recipes", feed, "operator")
    folder = bench.packs / BAKERY / "rule_groups"
    folder.mkdir()
    yaml_dump({"feed": "recipes", "match": {}}, folder / "ovens.yaml")


@pytest.mark.parametrize(
    ("dropped", "left"),
    [
        pytest.param(True, [], id="released"),
        pytest.param(False, ["org_b"], id="still-the-packs"),
    ],
)
def test_a_narrowed_group_gains_an_org_only_while_it_is_the_packs(
    bench: Bench, dropped: bool, left: list[str]
) -> None:
    _ship_group(bench)
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    _set(bench, "rule_groups", "ovens", orgs=["org_a"])
    if dropped:
        (bench.packs / BAKERY / "rule_groups/ovens.yaml").unlink()
    bench.ship(BAKERY, "1.1.0")

    updated = bench.ok(bench.act(BAKERY, "update", {"orgs": ["org_b"]}))

    assert actions(updated)["rule_groups/ovens"] == ("release" if dropped else "update")
    assert bench.crud.get("rule_groups", "ovens")["orgs"] == left


def test_a_group_that_is_not_valid_refuses_a_move_to_other_orgs(bench: Bench) -> None:
    _ship_group(bench)
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    text = "feed: recipes\nmatch: {}\norgs: org_a\n"
    damage(bench, "config/rule_groups/ovens.yaml", text)
    before = bench.crud.head_revision()

    refused = bench.act(BAKERY, "update", {"orgs": ["org_b"]})

    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")
    assert "rule_groups/ovens: orgs" in refused.json()["detail"]
    assert bench.crud.head_revision() == before
    # An update that moves no org leaves the group as it is.
    bench.ship(BAKERY, "1.1.0")
    bench.ok(bench.act(BAKERY, "update"))
    assert bench.crud.get("rule_groups", "ovens")["orgs"] == "org_a"


def test_a_source_the_pack_still_writes_follows_its_org(bench: Bench) -> None:
    bench.install(TELCO, orgs=["org_a", "org_b"], parameters=BGP)

    bench.ok(bench.act(TELCO, "update", {"orgs": ["org_b"], "parameters": {"bgp_org": "org_b"}}))

    source = bench.crud.get("sources", "bgp-updates")
    assert source["versions"][source["current"]]["fetcher"]["org"] == "org_b"


def test_an_update_never_brings_back_a_deleted_org(bench: Bench, api_settings) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    bench.app.state.org_registry.delete("org_b")
    assert "org_b" not in [
        o.name for o in OrgRegistry(Path(api_settings.config_dir) / "orgs").list()
    ]

    refused = bench.act(BAKERY, "update")
    updated = bench.act(BAKERY, "update", {"orgs": ["org_a"]})

    assert (refused.status_code, refused.json()["code"]) == (422, "unknown_org")
    assert "org_b" in refused.json()["detail"]
    bench.ok(updated)
    assert bench.crud.get("hunts", HUNT)["customers"] == ["org_a"]


@pytest.mark.parametrize("edited", [False, True])
def test_a_deleted_org_comes_off_every_pack_and_its_hunts_in_one_commit(
    bench: Bench, edited: bool
) -> None:
    _ship_group(bench)
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    bench.install(TELCO, orgs=["org_b"], parameters={"bgp_org": "org_b"})
    if edited:
        _set(bench, "hunts", HUNT, enabled=False)
        _set(bench, "rule_groups", "ovens", exclude=["one"])
    before = bench.states(BAKERY)
    history = bench.commits()

    taken_off = remove_org_from_packs(actor="admin", crud=bench.crud, org="org_b")

    assert taken_off == [BAKERY, TELCO]
    assert len(bench.commits()) == len(history) + 1
    assert [bench.crud.get("packs", p)["orgs"] for p in (BAKERY, TELCO)] == [["org_a"], []]
    hunt = bench.crud.get("hunts", HUNT)
    assert (hunt["customers"], list(hunt["customer_tenant_ids"])) == (["org_a"], ["org_a"])
    assert bench.crud.get("rule_groups", "ovens")["orgs"] == ["org_a"]
    assert bench.states(BAKERY) == before
    assert before[COLD] == before["rule_groups/ovens"] == ("edited" if edited else "installed")
    assert remove_org_from_packs(actor="admin", crud=bench.crud, org="org_b") == []
    # A pack left with no org needs one before it can move on.
    refused = bench.act(TELCO, "update")
    assert (refused.status_code, refused.json()["code"]) == (422, "invalid_pack")
    assert "name the orgs" in refused.json()["detail"]
    bench.ok(bench.act(TELCO, "update", {"orgs": ["org_a"], "parameters": BGP}))


@pytest.mark.parametrize("full", [False, True], ids=["whole", "stopped-part-way"])
def test_an_org_delete_takes_it_off_its_packs(
    bench: Bench, full: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    bench.install(TELCO, orgs=["org_a", "org_b"], parameters=BGP)
    state = bench.app.state
    # There is no ClickHouse, and the engine's own run would finish the delete.
    assert state.saved_objects_reconcile.close(30)
    cleared: list[str] = []
    stores = dataclasses.replace(
        state.org_lifecycle._stores, clear_saved=lambda _scope, name: cleared.append(name)
    )
    state.org_lifecycle._stores = stores

    def disk_full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        if full:
            patch.setattr("dfe_engine.orgs.bound_records.remove_org_from_packs", disk_full)
        gone = bench.client.delete("/api/v1/orgs/org_b", headers=bench.headers)

    assert (state.org_registry.get("org_b"), gone.is_success) == (None, not full), gone.text
    if full:
        assert bench.crud.get("packs", BAKERY)["orgs"] == ["org_a", "org_b"]
        assert state.org_registry.deletes.names() == ["org_b"]
        assert state.org_lifecycle.finish_marked_deletes(removed=[]).errors == []
    assert [bench.crud.get("packs", p)["orgs"] for p in (BAKERY, TELCO)] == [["org_a"]] * 2
    assert (state.org_registry.deletes.names(), "org_b" in cleared) == ([], True)


def test_an_org_clean_up_that_cant_read_main_says_so(bench: Bench) -> None:
    bench.remote.rename(bench.remote.with_name("away.git"))

    with pytest.raises(GitopsUnavailableError):
        remove_org_from_packs(actor="admin", crud=bench.crud, org="org_b")


@pytest.mark.parametrize(
    ("path", "body"),
    [
        pytest.param(
            "rule-groups/mine", {"feed": "recipes", "match": {}, "orgs": ["org_b"]}, id="group"
        ),
        pytest.param(
            "feeds/recipes/items/one/choice",
            {"sources": {"deliveries": {"org_b": {"stop": True}}}},
            id="choice",
        ),
    ],
)
def test_an_org_cant_take_a_name_a_group_or_choice_in_review_was_for(
    bench: Bench, path: str, body: dict[str, Any]
) -> None:
    _ship_group(bench)
    bench.install(BAKERY)
    item = {"id": "one", "body": "wants: x", "path": "a.yaml"}
    bench.crud.put("catalogue", "recipes/one", item, "test")
    bench.hold()
    headers = {**bench.headers, "If-None-Match": "*"}
    held = bench.client.put(f"/api/v1/{path}", json=body, headers=headers)
    assert held.status_code == 202, held.text
    branch = held.json()["review_branch"]
    gone = bench.client.delete("/api/v1/orgs/org_b", headers=bench.headers)
    assert gone.is_success, gone.text

    def make():
        return bench.client.post("/api/v1/orgs", json={"name": "org_b"}, headers=bench.headers)

    refused = make()
    assert (refused.status_code, refused.json()["code"]) == (409, "conflict"), refused.text
    assert branch in refused.json()["detail"]

    # Closing a review deletes its branch, which is what git keeps of it.
    porcelain.branch_delete(str(bench.remote), branch)
    made = make()
    assert made.status_code == 201, made.text


def test_an_org_cant_take_a_name_a_pack_in_review_was_for(bench: Bench) -> None:
    bench.hold()
    held = bench.act(BAKERY, "install", {"orgs": ["org_b"], "parameters": SETTINGS[BAKERY]}).json()
    bench.app.state.org_registry.delete("org_b")

    def make():
        return bench.client.post("/api/v1/orgs", json={"name": "org_b"}, headers=bench.headers)

    refused = make()
    assert (refused.status_code, refused.json()["code"]) == (409, "conflict"), refused.text
    assert held["review_branch"] in refused.json()["detail"]

    bench.merge(held["review_branch"])
    made = make()
    assert made.status_code == 201, made.text
    assert bench.crud.get("packs", BAKERY)["orgs"] == []


def test_an_org_clean_up_keeps_an_update_that_lands_beside_it(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    real = type(bench.crud).put_many
    beside = [{**bench.crud.get("packs", BAKERY), "version": "1.0.1"}]

    def raced(crud: Any, *args: Any, **kwargs: Any) -> Any:
        if beside:
            crud.put("packs", BAKERY, beside.pop(), "operator")
        return real(crud, *args, **kwargs)

    monkeypatch.setattr(type(bench.crud), "put_many", raced)

    assert remove_org_from_packs(actor="admin", crud=bench.crud, org="org_b") == [BAKERY]
    record = bench.crud.get("packs", BAKERY)
    assert (record["orgs"], record["version"]) == (["org_a"], "1.0.1")


@pytest.mark.parametrize(
    ("text", "status"),
    [
        pytest.param("orgs: [org_c", 503, id="names-the-org"),
        pytest.param("orgs: [org_c]", 503, id="parses-but-is-no-record"),
        pytest.param("orgs: [org_c-admins", 503, id="names-its-group"),
        pytest.param("orgs: [org_a, org_cc", 201, id="names-others"),
        pytest.param("", 503, id="empty"),
        pytest.param("\0\0\0", 503, id="zeroed"),
    ],
)
def test_an_unreadable_record_stops_only_the_create_it_may_name(
    bench: Bench, text: str, status: int
) -> None:
    bench.install(BAKERY, orgs=["org_a"])
    damage(bench, "packs/torn.yaml", text)

    made = bench.client.post("/api/v1/orgs", headers=bench.headers, json={"name": "org_c"})

    assert made.status_code == status, made.text
    assert (bench.app.state.org_registry.get("org_c") is None) == (status == 503)
    if status == 503:
        assert "pack record file 'torn.yaml'" in made.json()["detail"]


def test_an_org_delete_over_an_unreadable_record_changes_nothing(bench: Bench) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    damage(bench, "packs/torn.yaml", "orgs: [org_a")
    head = bench.crud.head_revision()

    stopped = bench.client.delete("/api/v1/orgs/org_b", headers=bench.headers)

    assert stopped.status_code == 503, stopped.text
    assert "pack record file 'torn.yaml'" in stopped.json()["detail"]
    assert bench.app.state.org_registry.get("org_b") is not None
    assert bench.crud.head_revision() == head


@pytest.mark.parametrize(("orgs", "status"), [(["org_a"], 409), (["org_a", "org_b"], 200)])
@pytest.mark.parametrize(
    ("ref", "dropped"),
    [
        pytest.param(COLD, False, id="hunt"),
        pytest.param(COLD, True, id="hunt-the-pack-drops"),
        pytest.param("rule_groups/ovens", False, id="rule-group"),
    ],
)
def test_an_org_comes_off_a_pack_only_while_what_names_it_can_be_read(
    bench: Bench, ref: str, dropped: bool, orgs: list[str], status: int
) -> None:
    _ship_group(bench)
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    damage(bench, f"config/{ref}.yaml")
    if dropped:
        bench.ship(BAKERY, "1.1.0", lambda folder: shutil.rmtree(folder / "hunts"))
    head = bench.crud.head_revision()

    made = bench.act(BAKERY, "update", {"orgs": orgs})

    assert made.status_code == status, made.text
    if status == 409:
        assert made.json()["objects"] == [ref]
        assert bench.crud.head_revision() == head


def test_an_org_clean_up_goes_round_a_record_naming_another(bench: Bench) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    damage(bench, "packs/torn.yaml", "orgs: [org_a")

    assert remove_org_from_packs(actor="admin", crud=bench.crud, org="org_b") == [BAKERY]


# -- Edits -----------------------------------------------------


def test_a_label_an_operator_added_is_an_edit_the_pack_leaves(bench: Bench) -> None:
    bench.install(BAKERY)
    source = bench.crud.get("sources", "deliveries")
    labels = {**source["metadata"]["labels"], "owner": "night-crew"}
    _set(bench, "sources", "deliveries", metadata={**source["metadata"], "labels": labels})
    bench.ship(
        BAKERY,
        "1.1.0",
        lambda folder: edit(folder / "sources" / "deliveries.yaml", description="Later"),
    )

    updated = bench.ok(bench.act(BAKERY, "update"))
    kept = next(o for o in updated["objects"] if o["name"] == "deliveries")
    after_update = bench.crud.get("sources", "deliveries")
    removed = bench.ok(bench.act(BAKERY, "remove"))

    assert (kept["action"], "metadata.labels.owner" in kept["differs"]) == ("keep", True)
    assert after_update["metadata"]["labels"] == labels
    assert actions(removed)["sources/deliveries"] == "release"
    assert bench.crud.get("sources", "deliveries")["metadata"]["labels"] == labels


def test_an_edit_the_pack_later_ships_is_the_packs_again(bench: Bench) -> None:
    bench.install(BAKERY)
    _set(bench, "hunts", HUNT, enabled=False)
    assert bench.states(BAKERY)[COLD] == "edited"

    bench.ship(
        BAKERY, "1.1.0", lambda folder: edit(folder / "hunts" / "cold-oven.yaml", enabled=False)
    )
    bench.ok(bench.act(BAKERY, "update"))

    assert bench.states(BAKERY)[COLD] == "installed"


def test_a_source_edit_the_pack_does_not_ship_is_never_the_packs(bench: Bench) -> None:
    bench.install(BAKERY)
    _set(bench, "sources", "deliveries", from_catalogue_item="bakery-import")
    bench.ship(BAKERY, "1.1.0")

    updated = bench.ok(bench.act(BAKERY, "update"))
    removed = bench.ok(bench.act(BAKERY, "remove"))

    assert actions(updated)["sources/deliveries"] == "keep"
    assert actions(removed)["sources/deliveries"] == "release"
    assert bench.crud.get("sources", "deliveries")["from_catalogue_item"] == "bakery-import"


def test_an_edit_the_packs_own_form_cannot_follow_blocks_no_update(bench: Bench) -> None:
    bench.install(BAKERY)
    _set(bench, "rules", "cold-oven", where_clause="toFloat64OrNull(toString(_json.celsius)) < 1")
    edit(bench.packs / BAKERY / "rules" / "cold-oven.yaml", source="no-such")
    edit(bench.packs / BAKERY / "pack.yaml", version="1.1.0")

    updated = bench.ok(bench.act(BAKERY, "update"))

    assert actions(updated)["rules/cold-oven"] == "keep"


def test_only_the_case_of_an_objects_name_can_change(bench: Bench) -> None:
    bench.install(BAKERY)

    def renamed(folder: Path) -> None:
        (folder / "hunts" / "cold-oven.yaml").rename(folder / "hunts" / "Cold-Oven.yaml")
        edit(folder / "hunts" / "Cold-Oven.yaml", name="Cold-Oven")

    bench.ship(BAKERY, "1.1.0", renamed)
    updated = bench.ok(bench.act(BAKERY, "update"))

    changed = actions(updated)
    assert (changed[COLD], changed["hunts/Cold-Oven"]) == ("delete", "create")
    assert bench.crud.list("hunts") == ["Cold-Oven"]


def test_what_reads_a_source_an_operator_deleted_is_not_shown(
    bench: Bench, console: FakeHyperDX
) -> None:
    bench.install(BAKERY)
    bench.crud.delete("sources", "deliveries", "operator")

    updated = bench.ok(bench.act(BAKERY, "update", {"parameters": {"min_celsius": 200}}))
    again = bench.act(BAKERY, "update", {"parameters": {"min_celsius": 210}})

    search = "console/searches/late-deliveries"
    assert (actions(updated)[search], search in actions(bench.ok(again))) == ("delete", False)
    assert [w for w in updated["warnings"] if w.startswith(f"{search} isn't shown")]
    assert [held["id"] for held in bench.crud.get("packs", BAKERY)["console"]] == ["ovens"]


def test_a_dashboard_left_out_for_one_source_can_lose_another(
    bench: Bench, console: FakeHyperDX
) -> None:
    path = bench.packs / BAKERY / "console" / "dashboards" / "ovens.yaml"
    tile = yaml_load(path)["tiles"][0]
    both = [{**tile, "config": {**tile["config"], "source": s}} for s in ("crates", "loaves")]
    edit(path, tiles=both)
    source = yaml_load(bench.packs / BAKERY / "sources" / "deliveries.yaml")
    for name in ("crates", "loaves"):
        body = {**source, "source": name, "match": {"field": "k", "value": name}}
        made = bench.client.post("/api/v1/sources", json=body, headers=bench.headers)
        assert made.status_code == 201, made.text
    bench.install(BAKERY)

    shown = []
    for at, name in enumerate(("crates", "loaves"), 1):
        bench.crud.delete("sources", name, "operator")
        bench.ship(BAKERY, f"1.{at}.0")
        bench.ok(bench.act(BAKERY, "update"))
        shown.append([held["id"] for held in bench.crud.get("packs", BAKERY)["console"]])

    assert shown == [["late-deliveries"], ["late-deliveries"]]


def test_a_search_on_a_source_an_operator_deleted_comes_back_with_it(
    bench: Bench, console: FakeHyperDX
) -> None:
    """The pack is one search, on a source that was never the pack's."""
    folder = bench.packs / BAKERY
    source = yaml_load(folder / "sources" / "deliveries.yaml")
    made = bench.client.post("/api/v1/sources", json=source, headers=bench.headers)
    assert made.status_code == 201, made.text
    for kind in ("sources", "rules", "hunts", "console/dashboards"):
        shutil.rmtree(folder / kind)
    edit(folder / "pack.yaml", parameters={})
    bench.install(BAKERY, parameters={})
    stored = bench.crud.get("sources", "deliveries")
    bench.crud.delete("sources", "deliveries", "operator")

    seen = []
    for version in ("1.1.0", "1.2.0", "1.3.0"):
        if version == "1.3.0":
            bench.crud.put("sources", "deliveries", stored, "operator")
        bench.ship(BAKERY, version)
        updated = actions(bench.ok(bench.act(BAKERY, "update")))
        seen.append(updated.get("console/searches/late-deliveries"))

    assert seen == ["delete", None, "create"]


def test_an_update_with_a_misspelt_source_leaves_the_search_shown(
    bench: Bench, console: FakeHyperDX
) -> None:
    bench.install(BAKERY)
    before = bench.crud.head_revision()
    bench.ship(BAKERY, "1.1.0")
    content("console/searches/late-deliveries.yaml", source="deliverys")(bench)

    refused = bench.act(BAKERY, "update")

    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")
    assert "it reads sources/deliverys" in refused.json()["detail"]
    assert bench.crud.head_revision() == before


def test_an_update_to_what_an_operator_already_wrote_is_the_packs_again(bench: Bench) -> None:
    bench.install(BAKERY)
    warmer, colder = ({"parameters": {"min_celsius": celsius}} for celsius in (200, 180))
    bench.ok(bench.act(BAKERY, "update", warmer))
    written = bench.crud.get("sources", "oven-temps")
    bench.ok(bench.act(BAKERY, "update", colder))
    bench.crud.put("sources", "oven-temps", written, "operator")

    updated = bench.ok(bench.act(BAKERY, "update", warmer))

    assert actions(updated)["sources/oven-temps"] == "update"
    assert bench.states(BAKERY)["sources/oven-temps"] == "installed"


def test_what_an_operator_deleted_stays_deleted(bench: Bench) -> None:
    bench.install(BAKERY)
    for kind, name in (("hunts", HUNT), ("sources", "oven-temps")):
        bench.crud.delete(kind, name, "operator")
    bench.ship(
        BAKERY,
        "1.1.0",
        lambda folder: edit(folder / "sources" / "deliveries.yaml", description="Later"),
    )
    shutil.rmtree(bench.packs / BAKERY / "console")

    updated = bench.ok(bench.act(BAKERY, "update"))

    assert {ref: a for ref, a in actions(updated).items() if not ref.startswith("console")} == {
        COLD: "missing",
        "rules/cold-oven": "keep",
        "sources/deliveries": "update",
        "sources/oven-temps": "missing",
    }
    assert any("rules/cold-oven" in warning for warning in updated["warnings"])
    again = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]}).json()
    assert (again["changed"], actions(again)[COLD]) == (False, "missing")


@pytest.mark.parametrize(
    "text",
    ["a: [", "- a\n", "[" * 3000 + "]" * 3000],
    ids=["not-yaml", "not-a-mapping", "nested-too-deep"],
)
def test_an_object_damaged_by_hand_is_an_edit_the_pack_leaves(bench: Bench, text: str) -> None:
    bench.install(BAKERY)
    damage(bench, "config/hunts/cold-oven.yaml", text)
    bench.ship(BAKERY, "1.1.0")

    assert bench.states(BAKERY)[COLD] == "edited"
    updated = bench.ok(bench.act(BAKERY, "update"))
    assert actions(updated)[COLD] == "keep"
    assert any(COLD in warning for warning in updated["warnings"])
    # Whether a damaged hunt reads the rule can't be told, so the rule stays till it's mended.
    refused = bench.act(BAKERY, "remove")
    assert (refused.status_code, refused.json()["objects"]) == (409, [COLD])
    bench.crud.delete("hunts", HUNT, "operator")
    assert actions(bench.ok(bench.act(BAKERY, "remove")))[COLD] == "missing"


def test_a_damaged_hunt_is_named_by_the_pass_and_stops_no_console(
    bench: Bench, backends: Backends, console: FakeHyperDX
) -> None:
    bench.install(BAKERY)
    damage(bench, f"config/{COLD}.yaml", "- a\n")

    bench.settle()

    assert bench.get(BAKERY)["unfinished"] == [f"{COLD}: it can't be read"]
    assert list(console.packs) == [BAKERY]


def test_a_rule_renamed_to_another_case_is_still_the_hunts(bench: Bench) -> None:
    bench.install(BAKERY)

    def renamed(folder: Path) -> None:
        edit(folder / "rules" / "cold-oven.yaml", name="Cold-Oven")
        (folder / "rules" / "cold-oven.yaml").rename(folder / "rules" / "Cold-Oven.yaml")
        edit(folder / "hunts" / "cold-oven.yaml", rules=["Cold-Oven"])

    bench.ship(BAKERY, "1.1.0", renamed)
    # An operator's hunt names the rule as it was, and wouldn't find it any more.
    hunt = {**bench.crud.get("hunts", HUNT), "display_name": "Mine"}
    bench.crud.put("hunts", "mine", hunt, "operator")
    refused = bench.act(BAKERY, "update")
    assert (refused.status_code, refused.json()["objects"]) == (409, ["hunts/mine"])
    bench.crud.delete("hunts", "mine", "operator")

    updated = bench.ok(bench.act(BAKERY, "update"))

    assert actions(updated)["rules/Cold-Oven"] == "create"
    assert actions(updated)["rules/cold-oven"] == "delete"


def test_an_edited_hunt_yaml_cannot_hold_again_refuses_the_move(bench: Bench) -> None:
    bench.install(BAKERY, orgs=["org_a", "org_b"])
    path = f"config/{COLD}.yaml"
    text = (bench.crud.repo_path / path).read_text(encoding="utf-8")
    edited = re.sub(r"(?m)^display_name: .*$", lambda _: r'display_name: "Cold\Novens"', text)
    assert edited != text
    damage(bench, path, edited)

    refused = bench.act(BAKERY, "update", {"orgs": ["org_a"]})

    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")
    assert COLD in refused.json()["detail"]


# -- Two packs with one object ---------------------------------


def _claim_the_hunt(bench: Bench) -> None:
    """Commit the record of a second pack that names the bakery's rule and hunt.

    Two reviews that each install one both merge, as the objects in them are the same bytes.
    The second pack's name sorts first, so an owner picked by name is the wrong one.
    """
    mine = bench.crud.get("packs", BAKERY)
    shared = [o for o in mine["objects"] if o["kind"] in ("rules", "hunts")]
    bench.crud.put(
        "packs", "abbey", {**mine, "name": "abbey", "objects": shared, "console": []}, "forge"
    )
    folder = bench.packs / "abbey"
    for kind in ("rules", "hunts"):
        shutil.copytree(bench.packs / BAKERY / kind, folder / kind)
    yaml_dump(
        {**yaml_load(bench.packs / BAKERY / "pack.yaml"), "name": "abbey"}, folder / "pack.yaml"
    )


def test_an_object_two_packs_hold_goes_with_the_last_of_them(bench: Bench) -> None:
    bench.install(BAKERY)
    _claim_the_hunt(bench)
    bench.settle()

    assert bench.states("abbey") == {COLD: "installed", "rules/cold-oven": "installed"}
    shared = f"{COLD} is in the packs abbey and bakery: remove all but one of them"
    assert shared in bench.get(BAKERY)["unfinished"]
    # The bakery's source is read by what it would leave to the second.
    assert bench.act(BAKERY, "remove").json()["objects"] == [COLD, "rules/cold-oven"]

    removed = bench.ok(bench.act("abbey", "remove"))
    bench.settle()

    assert set(actions(removed).values()) == {"release"}
    assert {"config/hunts/cold-oven.yaml", "config/rules/cold-oven.yaml"} <= bench.files()
    assert not [line for line in bench.get(BAKERY)["unfinished"] if "remove all but" in line]
    assert set(actions(bench.ok(bench.act(BAKERY, "remove"))).values()) == {"delete"}


def test_an_object_two_packs_hold_is_read_by_a_pack_that_needs_either(bench: Bench) -> None:
    bench.install(BAKERY)
    _claim_the_hunt(bench)
    folder = bench.packs / "cafe"
    hunt = yaml_load(bench.packs / BAKERY / "hunts" / "cold-oven.yaml")
    (folder / "hunts").mkdir(parents=True)
    hunt |= {"name": "cafe-ovens", "cron": "0 * * * *"}
    yaml_dump(hunt, folder / "hunts" / "cafe-ovens.yaml")
    base = yaml_load(bench.packs / BAKERY / "pack.yaml")
    cafe = {**base, "name": "cafe", "parameters": {}, "needs": {"packs": [BAKERY]}}
    yaml_dump(cafe, folder / "pack.yaml")

    assert actions(bench.install("cafe")) == {"hunts/cafe-ovens": "create"}


def test_an_update_leaves_what_the_other_pack_changed(bench: Bench) -> None:
    bench.install(BAKERY)
    _claim_the_hunt(bench)
    # Its hunt reads the bakery's source.
    edit(bench.packs / "abbey" / "pack.yaml", needs={"packs": [BAKERY]})

    changed = bench.ok(bench.act(BAKERY, "update", {"parameters": {"min_celsius": 200}}))
    bench.ship("abbey", "1.1.0")
    kept = bench.ok(bench.act("abbey", "update"))

    assert actions(changed)["rules/cold-oven"] == "update"
    assert actions(kept)["rules/cold-oven"] == "keep"
    assert "200" in bench.crud.get("rules", "cold-oven")["original_sql"]


# -- Needs between packs ---------------------------------------


@pytest.mark.parametrize("through", [[], ["mill"]], ids=["direct", "through-another"])
def test_a_need_that_leads_back_to_the_pack_is_refused(bench: Bench, through: list[str]) -> None:
    bench.install(BAKERY)
    chain = [BAKERY, *through, TELCO]
    for needed, name in pairwise(chain):
        if name != TELCO:
            folder = bench.packs / name
            shutil.copytree(bench.packs / BAKERY, folder)
            shutil.rmtree(folder / "sources")
            shutil.rmtree(folder / "console")
            for kind in ("rules", "hunts"):
                (folder / kind / "cold-oven.yaml").rename(folder / kind / f"{name}.yaml")
                edit(folder / kind / f"{name}.yaml", name=name)
            edit(folder / "hunts" / f"{name}.yaml", rules=[name])
        edit(bench.packs / name / "pack.yaml", name=name, needs={"packs": [needed]})
        bench.install(name, parameters=SETTINGS[TELCO if name == TELCO else BAKERY])
    bench.ship(BAKERY, "1.1.0")
    manifest(needs={"packs": [TELCO]})(bench)

    refused = bench.act(BAKERY, "update")

    assert (refused.status_code, refused.json()["code"]) == (409, "pack_needs_unmet")
    assert "needs it" in refused.json()["detail"]


# -- Records no one can read -----------------------------------


@pytest.mark.parametrize(
    "broken",
    [
        {"name": "other"},
        {"objects": None},
        {"objects": [{"kind": "ovens", "id": "x", "hash": "0" * 64}]},
        None,
    ],
    ids=["another-packs", "cut-short", "unknown-kind", "not-yaml"],
)
def test_an_unreadable_record_is_the_platforms_to_see(
    bench: Bench, broken: dict[str, Any] | None
) -> None:
    bench.install(BAKERY, orgs=["org_a"])
    held = [{"kind": "rules", "id": "torn", "hash": "0" * 64}]
    whole = {
        **bench.crud.get("packs", BAKERY),
        "name": "torn",
        "objects": held,
        "console": [],
        "apps": [],
    }
    damage(bench, "packs/torn.yaml", yaml_dump_string(whole))
    bench.ok(bench.act(BAKERY, "update"))
    damage(
        bench,
        "packs/torn.yaml",
        "a: [" if broken is None else yaml_dump_string({**whole, **broken}),
    )
    ada = caller_in_group(
        bench.app,
        bench.app.state.settings,
        "ada",
        roles=["org_admin"],
        org_ids=[],
        scope="org:org_a",
    )

    seen = bench.client.get("/api/v1/packs", headers=dict(ada.headers))
    listed = bench.ok(bench.client.get("/api/v1/packs", headers=bench.headers))["items"]

    assert [p["name"] for p in bench.ok(seen)["items"]] == [BAKERY]
    assert "torn" not in seen.text
    assert "packs/torn.yaml" in {p["name"]: p["problem"] for p in listed}["torn"]
    assert bench.get(BAKERY)["installed_version"] == "1.0.0"
    refused = bench.act(BAKERY, "update")
    assert (refused.status_code, refused.json()["code"]) == (409, "pack_record_unreadable")


@pytest.mark.parametrize("breaks", [content("rules/cold-oven.yaml", name="other")], ids=["name"])
def test_an_installed_pack_whose_folder_broke_can_still_be_removed(
    bench: Bench, breaks: Callable[[Bench], None]
) -> None:
    bench.install(BAKERY)
    breaks(bench)

    assert bench.get(BAKERY)["problem"]
    assert bench.act(BAKERY, "update").json()["code"] == "invalid_pack"
    bench.ok(bench.act(BAKERY, "remove"))


def test_an_update_keeps_the_default_a_first_install_filled(bench: Bench) -> None:
    path = bench.packs / BAKERY / "sources" / "deliveries.yaml"
    doc = yaml_load(path)
    del doc["display_name"]
    yaml_dump(doc, path)
    bench.install(BAKERY)
    before = bench.crud.get("sources", "deliveries")["display_name"]
    bench.ship(BAKERY, "1.1.0")

    updated = bench.ok(bench.act(BAKERY, "update"))

    assert before
    assert bench.crud.get("sources", "deliveries")["display_name"] == before
    assert actions(updated)["sources/deliveries"] == "unchanged"


@pytest.mark.parametrize("again", [False, True], ids=["deleted", "deleted-and-made-again"])
def test_an_org_deleted_while_a_pack_is_installed_is_left_off_it(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, again: bool
) -> None:
    commit = packs_api._commit

    def org_goes_first(*args: Any) -> Any:
        bench.app.state.org_registry.delete("org_b")
        if again:
            bench.app.state.org_registry.create("org_b")
        return commit(*args)

    monkeypatch.setattr(packs_api, "_commit", org_goes_first)

    installed = bench.install(BAKERY, orgs=["org_a", "org_b"])

    assert bench.crud.get("packs", BAKERY)["orgs"] == ["org_a"]
    assert bench.crud.get("hunts", HUNT)["customers"] == ["org_a"]
    assert [w for w in installed["warnings"] if "'org_b'" in w]
