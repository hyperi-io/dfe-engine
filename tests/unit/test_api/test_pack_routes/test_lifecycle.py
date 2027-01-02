#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_pack_routes/test_lifecycle.py
#  Purpose:      Installing, editing, updating and removing a pack through the API
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Two packs with nothing in common go through every step: mobile networks and bakery ovens."""

import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest

from dfe_engine.api.v1.packs import shipped_packs_directory
from dfe_engine.feeds.catalogue import catalogue_change, parse_tree
from dfe_engine.feeds.models import Feed
from dfe_engine.feeds.rule_pass import PassState
from dfe_engine.feeds.upstream import Upstream, UpstreamFile
from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitops.repo import PublishResult
from dfe_engine.yaml_utils import yaml_dump, yaml_dump_string, yaml_load
from tests.support.feed_pass import pass_now
from tests.support.feed_types import NAME, MadeUpType, NoTrials
from tests.support.held_callers import caller_in_group
from tests.unit.test_api.test_pack_routes.conftest import (
    BAKERY,
    FIXTURES,
    SETTINGS,
    TELCO,
    Bench,
    RecordingForge,
    actions,
    content,
    damage,
    edit,
    manifest,
)
from tests.unit.test_hyperdx.fake_hyperdx import FakeHyperDX

pytestmark = [pytest.mark.unit, pytest.mark.requires_schemas]

CONTENT = ("sources", "rules", "hunts")
CONSOLE = ("console/dashboards", "console/searches")


def _objects(pack: str) -> dict[str, list[str]]:
    """Each kind of object the fixture pack holds, by name."""
    return {
        kind: sorted(p.stem for p in (FIXTURES / pack / kind).glob("*.*"))
        for kind in (*CONTENT, *CONSOLE)
    }


def _pack_files(pack: str) -> set[str]:
    names = _objects(pack)
    return {f"packs/{pack}.yaml"} | {f"config/{k}/{n}.yaml" for k in CONTENT for n in names[k]}


def test_a_default_install_has_no_pack(bench: Bench) -> None:
    fixtures = bench.app.dependency_overrides.pop(shipped_packs_directory)
    listed = bench.ok(bench.client.get("/api/v1/packs", headers=bench.headers))["items"]

    assert {p["name"]: p["installed_version"] for p in listed} == {"xdr": None}
    assert bench.crud.list("packs") == []
    # A pack shipped beside it is offered the same way.
    bench.app.dependency_overrides[shipped_packs_directory] = fixtures
    listed = bench.ok(bench.client.get("/api/v1/packs", headers=bench.headers))["items"]
    assert {p["name"]: p["installed_version"] for p in listed} == {BAKERY: None, TELCO: None}


@pytest.mark.parametrize("pack", [TELCO, BAKERY])
def test_a_pack_goes_through_install_edit_update_and_remove(bench: Bench, pack: str) -> None:
    before, history = bench.files(), bench.commits()
    names = _objects(pack)

    installed = bench.install(pack, orgs=["org_b", "org_a"])

    assert bench.commits() == [f"cfg({pack}): install pack 1.0.0", *history]
    assert bench.files() - before == _pack_files(pack)
    assert set(actions(installed).values()) == {"create"}
    assert installed["sources_pending"] == names["sources"]
    record = bench.crud.get("packs", pack)
    assert (record["version"], record["orgs"]) == ("1.0.0", ["org_a", "org_b"])
    source = bench.crud.get("sources", names["sources"][0])
    assert source["metadata"]["labels"] == {"pack": pack, "pack_version": "1.0.0"}
    assert source["deployed_version"] == source["current"]
    hunt = bench.crud.get("hunts", names["hunts"][0])
    assert set(hunt["customer_tenant_ids"]) == {"org_a", "org_b"}

    again = bench.install(pack, orgs=["org_a", "org_b"])
    assert (again["changed"], len(bench.commits())) == (False, len(history) + 1)

    # An operator turns one hunt off, and the next release changes every rule and hunt.
    edited = names["hunts"][0]
    stored = {
        key: value
        for key, value in bench.crud.get("hunts", edited).items()
        if key not in ("customer_tenant_ids", "rules")
    }
    body = {**stored, "rules": [r["rule_name"] for r in hunt["rules"]], "enabled": False}
    put = bench.client.put(f"/api/v1/hunts/{edited}", json=body, headers=bench.headers)
    assert put.status_code == 200, put.text
    history = bench.commits()

    def quieter(folder: Path) -> None:
        for path in [*folder.glob("rules/*.yaml"), *folder.glob("hunts/*.yaml")]:
            edit(path, display_name=f"{path.stem}, second edition")

    bench.ship(pack, "1.1.0", quieter)
    assert bench.get(pack)["update_available"] is True
    updated = bench.ok(bench.act(pack, "update"))

    assert bench.commits() == [f"cfg({pack}): update pack 1.1.0", *history]
    kept = [o for o in updated["objects"] if o["action"] == "keep"]
    assert [(o["name"], o["differs"]) for o in kept] == [(edited, ["display_name", "enabled"])]
    assert bench.crud.get("hunts", edited)["enabled"] is False
    assert {actions(updated)[f"rules/{rule}"] for rule in names["rules"]} == {"update"}
    assert {actions(updated)[f"sources/{source}"] for source in names["sources"]} == {"unchanged"}
    states = bench.states(pack)
    assert [name for name, state in states.items() if state == "edited"] == [f"hunts/{edited}"]

    # The edited hunt is the operator's once the pack goes, and it reads the pack's source.
    refused = bench.act(pack, "remove")
    assert (refused.status_code, refused.json()["code"]) == (409, "pack_in_use")
    assert refused.json()["objects"] == [f"hunts/{edited}"]
    gone = bench.client.delete(f"/api/v1/hunts/{edited}", headers=bench.headers)
    assert gone.status_code == 204, gone.text
    history = bench.commits()

    removed = bench.ok(bench.act(pack, "remove"))

    assert bench.commits() == [f"cfg({pack}): remove pack 1.1.0", *history]
    assert actions(removed).pop(f"hunts/{edited}") == "missing"
    assert bench.files() == before
    assert bench.get(pack)["installed_version"] is None


def test_an_edited_object_nothing_else_needs_stays_as_the_operators(bench: Bench) -> None:
    bench.install(BAKERY)
    url = "/api/v1/sources/deliveries"
    body = yaml_load(FIXTURES / BAKERY / "sources" / "deliveries.yaml")
    put = bench.client.put(url, json={**body, "description": "Mine now"}, headers=bench.headers)
    assert put.status_code == 200, put.text

    removed = bench.ok(bench.act(BAKERY, "remove"))

    assert actions(removed)["sources/deliveries"] == "release"
    assert bench.crud.get("sources", "deliveries")["description"] == "Mine now"
    assert "config/sources/oven-temps.yaml" not in bench.files()
    # It is the operator's, so the pack can't take it back.
    refused = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": {"min_celsius": 1}})
    assert refused.json()["objects"] == ["sources/deliveries"]


def test_an_update_follows_the_settings_and_the_contents(bench: Bench) -> None:
    bench.install(BAKERY)

    def next_edition(folder: Path) -> None:
        (folder / "sources" / "deliveries.yaml").unlink()
        shutil.rmtree(folder / "console" / "searches")
        edit(
            folder / "sources" / "oven-temps.yaml",
            schema={"meta_schema": "meta/syslog", "meta_schema_version": "1.0.0", "ttl_days": 7},
        )
        later = yaml_load(folder / "pack.yaml")
        del later["parameters"]["schedule"]
        yaml_dump(later, folder / "pack.yaml")
        edit(folder / "hunts" / "cold-oven.yaml", cron="0 * * * *", name="cold-oven-hourly")
        (folder / "hunts" / "cold-oven.yaml").rename(folder / "hunts" / "cold-oven-hourly.yaml")

    changed = bench.ok(
        bench.act(BAKERY, "update", {"orgs": ["org_b"], "parameters": {"min_celsius": 200}})
    )
    assert actions(changed) == {
        "console/dashboards/ovens": "update",
        "console/searches/late-deliveries": "unchanged",
        "hunts/cold-oven": "update",
        "rules/cold-oven": "update",
        "sources/deliveries": "unchanged",
        "sources/oven-temps": "update",
    }
    assert "200" in bench.crud.get("rules", "cold-oven")["original_sql"]

    bench.ship(BAKERY, "2.0.0", next_edition)
    updated = bench.ok(bench.act(BAKERY, "update"))

    assert actions(updated) == {
        "console/dashboards/ovens": "unchanged",
        "console/searches/late-deliveries": "delete",
        "hunts/cold-oven": "delete",
        "hunts/cold-oven-hourly": "create",
        "rules/cold-oven": "unchanged",
        "sources/deliveries": "delete",
        "sources/oven-temps": "update",
    }
    assert "200" in bench.crud.get("rules", "cold-oven")["original_sql"]
    assert bench.crud.get("hunts", "cold-oven-hourly")["customers"] == ["org_b"]
    # Another table shape is another version of the source, recorded as deployed with the change.
    source = bench.crud.get("sources", "oven-temps")
    assert (source["current"], source["deployed_version"]) == ("2.0.0", "2.0.0")


def _operators_hunt(bench: Bench) -> None:
    """Store an operator's own hunt on the bakery pack's rule."""
    hunt = {
        "name": "night-shift",
        "cron": "0 * * * *",
        "customers": ["org_a"],
        "rules": ["cold-oven"],
        "global_source_table_name": "dfe.oven-temps",
    }
    made = bench.client.post("/api/v1/hunts", json=hunt, headers=bench.headers)
    assert made.status_code == 201, made.text


def _operators_hot_oven(bench: Bench) -> None:
    """Store an operator's own rule on the bakery pack's source."""
    rule = {"name": "hot-oven", "severity": "low", "source": "oven-temps"}
    made = bench.client.post(
        "/api/v1/rules", json={**rule, "where_clause": "_json.celsius = 400"}, headers=bench.headers
    )
    assert made.status_code == 201, made.text


def _operators_hunt_on_a_table(bench: Bench) -> None:
    """Store a hunt whose own rule names no source, so only the hunt reads the pack's table."""
    bench.crud.put("rules", "any", {"display_name": "Any", "where_clause": "1 = 2"}, "operator")
    doc = {"cron": "0 * * * *", "customers": ["org_a"], "rules": [{"rule_name": "any"}]}
    bench.crud.put("hunts", "day-shift", {**doc, "global_source_table_name": "oven-temps"}, "op")


def _operators_hunt_with_org_lists(bench: Bench) -> None:
    """Store a hunt that lists its orgs as a generated one does, under a name of its own."""
    doc = {"org_lists": {"a": ["org_a"]}, "rules": [{"rule_name": "cold-oven", "orgs": "a"}]}
    bench.crud.put("hunts", "late-shift", {"cron": "0 * * * *", **doc}, "operator")


def _operators_route(bench: Bench) -> None:
    """Store a fetcher that hands some of its records to the bakery pack's source."""
    fetcher = {
        "source_type": "crates_io",
        "config": {"crates": ["dfe-fetcher"]},
        "routes": [{"source": "oven-temps", "match": {"field": "kind", "value": "oven"}}],
    }
    body = {"source": "crates", "schema": {"meta_schema": "meta/syslog"}, "fetcher": fetcher}
    made = bench.client.post("/api/v1/sources", json=body, headers=bench.headers)
    assert made.status_code == 201, made.text


def _operators_sql_rule(bench: Bench) -> None:
    """Store a rule holding only its own SELECT on the bakery pack's table."""
    sql = "SELECT * FROM dfe.`oven-temps` WHERE 1 = 1"
    bench.crud.put("rules", "by-hand", {"original_sql": sql}, "operator")


def _operators_route_that_wont_load(bench: Bench) -> None:
    _operators_route(bench)
    stored = bench.crud.get("sources", "crates")
    bench.crud.put("sources", "crates", {**stored, "state": "no-such-state"}, "operator")


def _drop_all_but_deliveries(folder: Path) -> None:
    for kind in ("rules", "hunts", "console"):
        shutil.rmtree(folder / kind)
    (folder / "sources" / "oven-temps.yaml").unlink()


@pytest.mark.parametrize("change", ["update", "remove"])
@pytest.mark.parametrize(
    ("reader", "reads"),
    [
        (_operators_hunt, "hunts/night-shift reads rules/cold-oven"),
        (_operators_hunt_with_org_lists, "hunts/late-shift reads rules/cold-oven"),
        (_operators_hot_oven, "rules/hot-oven reads sources/oven-temps"),
        (_operators_hunt_on_a_table, "hunts/day-shift reads sources/oven-temps"),
        (_operators_route, "sources/crates reads sources/oven-temps"),
        (_operators_sql_rule, "rules/by-hand reads sources/oven-temps"),
        (_operators_route_that_wont_load, "sources/crates can't be read"),
    ],
)
def test_an_object_an_operator_reads_is_not_dropped(
    bench: Bench, reader: Callable[[Bench], None], reads: str, change: str
) -> None:
    bench.install(BAKERY)
    reader(bench)
    bench.ship(BAKERY, "2.0.0", _drop_all_but_deliveries)
    history = bench.commits()

    refused = bench.act(BAKERY, change)

    assert (refused.status_code, refused.json()["code"]) == (409, "pack_in_use")
    assert reads in refused.json()["detail"]
    assert refused.json()["objects"] == [reads.split()[0]]
    assert bench.commits() == history


def _operators_rule(bench: Bench) -> None:
    bench.crud.put("rules", "Cold-Oven", {"display_name": "Mine"}, "operator")


def _another_packs_source(bench: Bench) -> None:
    """Ship and install a second pack that also holds the bakery's delivery source."""
    folder = bench.packs / "grocer"
    (folder / "sources").mkdir(parents=True)
    source = bench.packs / BAKERY / "sources" / "deliveries.yaml"
    shutil.copy(source, folder / "sources")
    grocer = {**yaml_load(bench.packs / BAKERY / "pack.yaml"), "name": "grocer"}
    yaml_dump({**grocer, "parameters": {}}, folder / "pack.yaml")
    bench.install("grocer")


def _stack(version: str) -> Callable[[Bench], None]:
    def change(bench: Bench) -> None:
        bench.app.state.settings.stack_version = version
        manifest(needs={"dfe": ">=3"})(bench)

    return change


_FEED = {"type": NAME, "from": "git", "location": "https://93.184.216.34/recipes.git"}


def _group_on_a_broken_feed(bench: Bench) -> None:
    """Ship a group whose feed is there and doesn't validate."""
    damage(bench, "config/feeds/recipes.yaml", f"type: {NAME}\n")
    _shipped("rule_groups/ovens.yaml", feed="recipes", match={})(bench)


def _shipped(relative: str, **doc: Any) -> Callable[[Bench], None]:
    """A content file the bakery ships besides its own."""

    def write(bench: Bench) -> None:
        target = bench.packs / BAKERY / relative
        target.parent.mkdir(exist_ok=True)
        yaml_dump(doc, target)

    return write


@pytest.mark.parametrize(
    ("arrange", "body", "status", "code", "reason"),
    [
        pytest.param(
            _operators_rule, {}, 409, "pack_object_taken", "rules/cold-oven", id="operators-object"
        ),
        pytest.param(
            _another_packs_source,
            {},
            409,
            "pack_object_taken",
            "sources/deliveries (pack 'grocer')",
            id="another-packs-object",
        ),
        pytest.param(None, {"orgs": ["nobody"]}, 422, "unknown_org", "nobody", id="unknown-org"),
        pytest.param(None, {"orgs": []}, 422, "validation_error", "", id="no-org"),
        pytest.param(None, {"orgs": [""]}, 422, "validation_error", "", id="blank-org"),
        pytest.param(None, {"orgs": ["org_a", " "]}, 422, "validation_error", "", id="space-org"),
        pytest.param(
            None,
            {"parameters": {"min_celsius": 1, "schedul": None}},
            422,
            "invalid_pack",
            "'schedul'",
            id="unknown-null",
        ),
        pytest.param(
            None,
            {"parameters": {"min_celsius": 1, "schedule": "a\u0085b"}},
            422,
            "invalid_pack",
            "'schedule'",
            id="text-yaml-loses",
        ),
        pytest.param(
            None, {"parameters": {}}, 422, "invalid_pack", "'min_celsius' has no", id="unfilled"
        ),
        pytest.param(
            None,
            {"parameters": {"min_celsius": "hot"}},
            422,
            "invalid_pack",
            "not of type integer",
            id="wrong-type",
        ),
        pytest.param(
            manifest(needs={"packs": ["mill"]}), {}, 409, "pack_needs_unmet", "mill", id="needs"
        ),
        pytest.param(_stack("2.9.1"), {}, 409, "pack_needs_unmet", "this is 2.9.1", id="too-old"),
        pytest.param(
            _shipped("rule_groups/ovens.yaml", feed="no-such"),
            {},
            422,
            "pack_content_refused",
            "there is no feed 'no-such'",
            id="group-of-no-feed",
        ),
        pytest.param(
            _shipped("rule_groups/ovens.yaml", feed="recipes", orgs=["org_b"]),
            {},
            422,
            "pack_content_refused",
            "takes its orgs from the install",
            id="group-naming-orgs",
        ),
        pytest.param(
            _group_on_a_broken_feed,
            {},
            422,
            "pack_content_refused",
            "feeds/recipes",
            id="group-on-a-feed-that-does-not-validate",
        ),
        pytest.param(
            _shipped("feeds/recipes.yaml", **_FEED),
            {},
            422,
            "pack_content_refused",
            "reads no feed type",
            id="feed-of-a-type-the-engine-reads-none-of",
        ),
        pytest.param(
            _shipped(
                "feeds/recipes.yaml",
                **{**_FEED, "type": "sigma", "location": "https://127.0.0.1/recipes.git"},
            ),
            {},
            422,
            "pack_content_refused",
            "is blocked",
            id="feed-on-a-blocked-host",
        ),
        pytest.param(
            manifest(colour="red"), {}, 422, "invalid_pack", "colour", id="broken-manifest"
        ),
        # Each kind meets the check its own save runs.
        pytest.param(
            content("sources/deliveries.yaml", match={"field": "kind", "value": "oven"}),
            {},
            422,
            "pack_content_refused",
            "already used by enabled source",
            id="two-sources-one-match",
        ),
        pytest.param(
            content("sources/deliveries.yaml", schema={"meta_schema": "meta/no-such"}),
            {},
            422,
            "pack_content_refused",
            "sources/deliveries",
            id="unbuildable-schema",
        ),
        pytest.param(
            content("rules/cold-oven.yaml", where_clause="1 = 1"),
            {},
            422,
            "pack_content_refused",
            "rules/cold-oven",
            id="rule-matching-everything",
        ),
        pytest.param(
            content("rules/cold-oven.yaml", source="no-such"),
            {},
            422,
            "pack_content_refused",
            "no-such",
            id="rule-on-no-source",
        ),
        pytest.param(
            content("hunts/cold-oven.yaml", rules=["no-such"]),
            {},
            422,
            "pack_content_refused",
            "no-such",
            id="hunt-on-no-rule",
        ),
        pytest.param(
            content("hunts/cold-oven.yaml", customers=["org_b"]),
            {},
            422,
            "pack_content_refused",
            "takes its customers from the install",
            id="hunt-naming-orgs",
        ),
    ],
)
def test_a_refused_install_writes_nothing(
    bench: Bench,
    arrange: Callable[[Bench], None] | None,
    body: dict[str, Any],
    status: int,
    code: str,
    reason: str,
) -> None:
    if arrange is not None:
        arrange(bench)
    before = bench.crud.head_revision()

    refused = bench.act(
        BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY], **body}
    )

    assert (refused.status_code, refused.json().get("code")) == (status, code), refused.text
    assert reason in refused.text
    assert bench.crud.head_revision() == before


def test_other_settings_need_an_update_and_a_needed_pack_stays(bench: Bench) -> None:
    manifest(needs={"packs": [TELCO], "dfe": ">=2.2"})(bench)
    bench.install(TELCO)
    first = bench.install(BAKERY)
    assert "isn't known" in first["warnings"][0]

    again = bench.act(BAKERY, "install", {"orgs": ["org_b"], "parameters": SETTINGS[BAKERY]})
    needed = bench.act(TELCO, "remove")
    absent = bench.act("no-such", "remove")

    assert [r.json()["code"] for r in (again, needed, absent)] == [
        "pack_installed",
        "pack_in_use",
        "pack_not_installed",
    ]
    assert needed.json()["objects"] == [f"packs/{BAKERY}"]


@pytest.mark.parametrize("change", ["install", "update", "remove"])
def test_a_plan_says_what_the_change_does_and_writes_nothing(bench: Bench, change: str) -> None:
    body = {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]}
    if change != "install":
        bench.install(BAKERY)
        bench.ship(BAKERY, "1.1.0")
    before = bench.crud.head_revision()

    planned = bench.ok(bench.act(BAKERY, "plan", {**body, "change": change}))
    sent = None if change == "remove" else body
    rehearsed = bench.ok(bench.act(BAKERY, change, sent, dry_run=True))
    assert bench.crud.head_revision() == before
    done = bench.ok(bench.act(BAKERY, change, sent))

    assert planned == rehearsed
    assert planned["dry_run"] is True
    assert (planned["objects"], planned["to_version"]) == (done["objects"], done["to_version"])


class _RacedCrud(GitCrud):
    """A real deploy repo where another writer commits just before each change of several objects."""

    def put_many(self, *args: Any, **kwargs: Any) -> PublishResult:
        self.put("helmvars", "elsewhere-values", {"replicas": 2}, "operator")
        return super().put_many(*args, **kwargs)


def test_a_change_checked_against_an_older_repo_is_not_committed(bench: Bench) -> None:
    real, before = bench.crud, bench.files()
    bench.app.state.gitcrud = _RacedCrud(registry=real.registry, repo=real.repo)

    refused = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    assert (refused.status_code, refused.json()["code"]) == (409, "conflict")
    assert bench.files() == before


def test_where_writes_are_held_each_whole_change_is_one_review(
    bench: Bench, forge: RecordingForge
) -> None:
    before = bench.files()
    body = {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]}

    held = bench.act(BAKERY, "install", body)

    assert held.status_code == 202, held.text
    review = held.json()
    assert held.headers["X-DFE-Review-Required"] == "true"
    assert (review["pr_url"], forge.titles) == (
        "http://forge/pr/1",
        ["cfg(bakery): install pack 1.0.0"],
    )
    assert review["sources_pending"] == ["deliveries", "oven-temps"]
    assert bench.files() == before
    assert bench.get(BAKERY)["installed_version"] is None
    assert bench.review_files(review["review_branch"]) - before == _pack_files(BAKERY)

    # The same install again finds its own review, and a different one is told of it.
    again = bench.act(BAKERY, "install", body)
    other = bench.act(BAKERY, "install", {**body, "orgs": ["org_b"]})
    assert (again.status_code, again.json()["review_branch"]) == (202, review["review_branch"])
    assert (other.status_code, other.json()["code"]) == (409, "pack_in_review")
    assert review["review_branch"] in other.json()["detail"]

    bench.merge(review["review_branch"])
    assert bench.get(BAKERY)["installed_version"] == "1.0.0"
    merged = bench.files()
    updated = bench.act(BAKERY, "update", {"parameters": {"min_celsius": 200}})
    removed = bench.act(BAKERY, "remove")

    assert [r.status_code for r in (updated, removed)] == [202, 202]
    assert bench.files() == merged
    assert bench.review_files(updated.json()["review_branch"]) == merged
    assert bench.review_files(removed.json()["review_branch"]) == before


def test_an_org_admin_sees_its_own_packs_and_changes_none(bench: Bench, app, api_settings) -> None:
    bench.install(TELCO, orgs=["org_a", "org_b"])
    bench.install(BAKERY, orgs=["org_b"])
    ada = caller_in_group(
        app, api_settings, "ada", roles=["org_admin"], org_ids=[], scope="org:org_a"
    )
    # One client, so every request meets the write turn on the event loop the app started on.
    held = dict(ada.headers)

    listed = bench.ok(bench.client.get("/api/v1/packs", headers=held))["items"]

    assert [(p["name"], p["orgs"]) for p in listed] == [(TELCO, ["org_a"])]
    detail = bench.client.get(f"/api/v1/packs/{TELCO}", headers=held)
    assert detail.status_code == 200, detail.text
    withheld = ("needs_dfe", "needs_packs", "needs_apps", "parameters", "objects", "unfinished")
    withheld += ("contents",)
    assert [detail.json()[name] for name in withheld] == [None] * len(withheld)
    assert "org_b" not in detail.text
    assert bench.client.get(f"/api/v1/packs/{BAKERY}", headers=held).status_code == 404
    for change in ("plan", "install", "update", "remove"):
        body = {"orgs": ["org_a"]} if change == "install" else {}
        refused = bench.client.post(f"/api/v1/packs/{TELCO}/{change}", json=body, headers=held)
        assert refused.status_code == 403, (change, refused.text)
    # The deploy repo's own browser shows the record to no one it isn't whole for.
    browsed = bench.client.get("/api/v1/gitops/classes/packs/resources", headers=held)
    assert browsed.status_code == 403


def test_a_viewer_with_no_grant_sees_no_pack(bench: Bench, viewer_headers) -> None:
    assert bench.client.get("/api/v1/packs", headers=viewer_headers).status_code == 403


def test_a_broken_pack_is_listed_with_its_problem(bench: Bench) -> None:
    (bench.packs / BAKERY / "run.sh").write_text("true\n", encoding="utf-8")

    listed = bench.ok(bench.client.get("/api/v1/packs", headers=bench.headers))["items"]

    assert {p["name"]: bool(p["problem"]) for p in listed} == {BAKERY: True, TELCO: False}
    assert "run.sh" in listed[0]["problem"]


def test_a_source_waits_for_its_table_and_the_record_says_so(bench: Bench) -> None:
    # A fetcher into the shared landing table names no schema, so it has no table to wait for.
    yaml_dump(
        {
            "source": "deliveries",
            "fetcher": {
                "source_type": "crates_io",
                "config": {"crates": ["dfe-fetcher"]},
                "topic": "main",
            },
        },
        bench.packs / BAKERY / "sources" / "deliveries.yaml",
    )
    # Nor has it an entry in the console for a search to read.
    content("console/searches/late-deliveries.yaml", source="oven-temps")(bench)
    installed = bench.install(BAKERY)

    applied = {f"{o['kind']}/{o['name']}": o["applied"] for o in bench.get(BAKERY)["objects"]}

    assert installed["sources_pending"] == ["oven-temps"]
    assert applied == {
        "console/dashboards/ovens": False,
        "console/searches/late-deliveries": False,
        "hunts/cold-oven": None,
        "rules/cold-oven": None,
        "sources/deliveries": None,
        "sources/oven-temps": False,
    }


def test_a_record_that_does_not_parse_stops_every_change(bench: Bench) -> None:
    bench.crud.put("packs", "torn", {"name": "torn", "objects": "none"}, "operator")

    refused = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    assert (refused.status_code, refused.json()["code"]) == (409, "pack_record_unreadable")
    assert "packs/torn.yaml" in refused.json()["detail"]


@pytest.mark.parametrize(
    ("file", "text", "shown"),
    [
        pytest.param("torn.yaml", "version: 9999-12-31T23:59:59.9999999Z\n", "torn", id="date"),
        pytest.param("torn.yaml", "objects: !!omap [{a: 1}, {a: 2}]\n", "torn", id="omap"),
        pytest.param(os.fsdecode(b"b\xffd.yaml"), "a: 1\n", "b\\xffd", id="name_not_utf_8"),
    ],
)
def test_a_damaged_record_is_listed_with_its_problem_beside_the_others(
    bench: Bench, file: str, text: str, shown: str
) -> None:
    bench.install(BAKERY)
    (bench.crud.repo_path / "packs" / file).write_text(text, encoding="utf-8")

    listed = bench.ok(bench.client.get("/api/v1/packs", headers=bench.headers))["items"]

    packs = {pack["name"]: pack for pack in listed}
    assert set(packs) == {BAKERY, TELCO, shown}
    assert f"packs/{shown}.yaml" in packs[shown]["problem"]
    assert packs[BAKERY]["installed_version"] == bench.get(BAKERY)["installed_version"]


def test_contents_are_what_is_installed_and_else_what_an_install_brings(bench: Bench) -> None:
    def contents(pack: str = BAKERY) -> set[tuple[str, str]] | None:
        held = bench.get(pack)["contents"]
        return held if held is None else {(item["kind"], item["name"]) for item in held}

    offered = contents()
    assert offered is not None
    assert ("hunts", "cold-oven") in offered

    bench.install(BAKERY)
    assert contents() == offered
    bench.ship(BAKERY, "9.0.0", lambda pack: (pack / "hunts" / "cold-oven.yaml").unlink())
    assert contents() == offered
    shutil.rmtree(bench.packs / BAKERY)
    assert contents() == offered

    bench.install(TELCO)
    damage(bench, f"packs/{TELCO}.yaml")
    assert contents(TELCO) is None


def test_the_pages_example_installs(bench: Bench, console: FakeHyperDX) -> None:
    page = (FIXTURES.parents[2] / "docs" / "control-plane" / "packs.md").read_text(encoding="utf-8")
    examples = re.findall(r"```(?:text|yaml)\n(.*?)```", page, re.DOTALL)
    tree, declared, search = (
        next(example for example in examples if example.startswith(start))
        for start in ("bakery/\n", "name: bakery\n", "name: Late deliveries\n")
    )
    folder = bench.packs / BAKERY
    files = {path.relative_to(folder).as_posix() for path in folder.rglob("*.yaml")}
    assert {line.strip() for line in tree.splitlines()[1:]} == files
    (folder / "pack.yaml").write_text(declared, encoding="utf-8")
    shown = folder / "console" / "searches" / "late-deliveries.yaml"
    shown.write_text(search, encoding="utf-8")

    installed = bench.install(BAKERY)

    assert actions(installed)["helmvars/dfe-archiver-default-values"] == "create"
    assert not [warning for warning in installed["warnings"] if "console" in warning]


def _drop_the_feed(folder: Path) -> None:
    (folder / "feeds/recipes.yaml").unlink()
    (folder / "rule_groups/ovens.yaml").unlink()


def _catalogue(*names: str) -> list[tuple[str, str, dict[str, Any]]]:
    """Catalogue items as a fetch stores them."""
    said = {"title": "", "body": "wants: x", "path": "a.yaml", "labels": {"level": "high"}}
    return [("catalogue", name, {"id": name.partition("/")[2], **said}) for name in names]


def test_an_installed_pack_is_named_on_its_feed_and_group_until_removed(bench: Bench) -> None:
    bench.app.state.feed_types = {NAME: MadeUpType()}
    _shipped("feeds/recipes.yaml", **_FEED)(bench)
    _shipped("rule_groups/ovens.yaml", feed="recipes", match={"level": ["high"]})(bench)
    offered = bench.get(BAKERY)
    held = {(item["kind"], item["name"]) for item in offered["contents"]}
    assert {("feeds", "recipes"), ("rule_groups", "ovens")} <= held
    assert offered["objects"] == []

    bench.install(BAKERY)
    own = [
        ("feeds", "mine", _FEED),
        ("rule_groups", "mine", {"feed": "mine", "match": {}, "orgs": ["org_a"]}),
    ]
    bench.crud.put_many(own, "admin", "cfg: a person's own")

    def named(kind: str) -> dict[str, str | None]:
        url = f"/api/v1/{kind}"
        rows = bench.ok(bench.client.get(url, headers=bench.headers))["items"]
        for row in rows:
            single = bench.ok(bench.client.get(f"{url}/{row['name']}", headers=bench.headers))
            assert single["pack"] == row["pack"]
        return {row["name"]: row["pack"] for row in rows}

    assert named("feeds") == {"recipes": BAKERY, "mine": None}
    assert named("rule-groups") == {"ovens": BAKERY, "mine": None}
    bench.ok(bench.act(BAKERY, "remove"))
    assert (named("feeds"), named("rule-groups")) == ({"mine": None}, {"mine": None})


@pytest.mark.parametrize("change", ["update", "remove"])
def test_a_pack_s_feed_and_group_go_to_its_orgs_and_leave_with_it(
    bench: Bench, change: str
) -> None:
    bench.app.state.feed_types = {NAME: MadeUpType()}
    _shipped("feeds/recipes.yaml", **_FEED)(bench)
    _shipped("rule_groups/ovens.yaml", feed="recipes", match={"level": ["high"]})(bench)

    bench.install(BAKERY)

    assert bench.crud.get("feeds", "recipes")["type"] == NAME
    group = {"feed": "recipes", "match": {"level": ["high"]}, "orgs": ["org_a"]}
    assert bench.crud.get("rule_groups", "ovens") == {**group, "include": [], "exclude": []}
    fetched = ("catalogue", "recipes/_fetch", {"revision": "1", "location": _FEED["location"]})
    stops = {"sources": {"deliveries": {"org_a": {"stop": True}}}}
    kept = [
        fetched,
        *_catalogue("recipes/one", "recipes-2/one"),
        ("rule_choices", "recipes/one", {"off": True}),
        ("rule_choices", "recipes/gone", stops),
        ("rule_choices", "recipes-2/one", {"off": True}),
        ("rule_groups", "mine", {**group, "match": {}}),
    ]
    bench.crud.put_many(kept, "admin", "cfg: fetched")
    bench.ship(BAKERY, "2.0.0", _drop_the_feed)
    refused = bench.act(BAKERY, change)
    assert (refused.status_code, refused.json()["code"]) == (409, "pack_in_use")

    bench.crud.put_many([], "admin", "cfg: gone", deletions=[("rule_groups", "mine")])
    before = len(bench.commits())
    planned = bench.ok(bench.act(BAKERY, change, dry_run=True))
    chosen = (
        "the rule choices made on feed 'recipes' are deleted with it: recipes/gone, recipes/one"
    )
    assert chosen in planned["warnings"]
    bench.ok(bench.act(BAKERY, change))

    assert len(bench.commits()) == before + 1
    assert bench.files("config/feeds/", "config/rule_groups/") == set()
    assert bench.files("config/catalogue/", "config/rule_choices/") == {
        "config/catalogue/recipes-2/one.yaml",
        "config/rule_choices/recipes-2/one.yaml",
    }


def test_what_a_feed_wrote_holds_no_pack_back(bench: Bench) -> None:
    assert bench.app.state.rule_feeds_pass.close(30)
    bench.app.state.feed_types = {NAME: MadeUpType()}
    bench.app.state.rule_trials = NoTrials()
    bench.install(BAKERY)
    source = bench.crud.get("sources", "deliveries")
    bench.crud.put("sources", "mine", {**source, "source": "mine", "match": None}, "admin")
    written = [
        ("feeds", "core", {**_FEED, "trial": {"days": 0}}),
        ("rule_groups", "every", {"feed": "core", "match": {}, "orgs": ["org_a"]}),
        *_catalogue("core/one"),
    ]
    bench.crud.put_many(written, "admin", "cfg: a feed")
    made = pass_now(bench.app)
    assert made.state is PassState.DONE, made.detail
    assert {"feeds_deliveries", "feeds_mine"} <= set(bench.crud.list("hunts"))
    rules = set(bench.crud.list("rules"))

    bench.ok(bench.act(BAKERY, "remove"))
    left = pass_now(bench.app)

    assert left.state is PassState.DONE, left.detail
    assert bench.crud.list("sources") == ["main", "mine"]
    assert bench.crud.list("hunts") == ["feeds_mine"]
    [rule] = bench.crud.list("rules")
    assert rule in rules
    assert bench.crud.get("rules", rule)["origin"]["source"] == "mine"


def _sigma_id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, name))


def _sigma(name: str, product: str, **said: str) -> str:
    """A Sigma rule on one program started, high and tested unless *said* differs."""
    rule = {
        "title": name,
        "id": _sigma_id(name),
        "status": "test",
        "level": "high",
        "author": "A. Baker",
        "logsource": {"product": product, "category": "process_creation"},
        "detection": {"selection": {"CommandLine|contains": name}, "condition": "selection"},
    }
    return yaml_dump_string({**rule, **said})


def test_the_xdr_pack_runs_core_rules_on_its_own_sources(bench: Bench) -> None:
    assert bench.app.state.rule_feeds_pass.close(30)
    bench.app.state.rule_trials = NoTrials()
    shutil.copytree(shipped_packs_directory() / "xdr", bench.packs / "xdr")
    bench.install("xdr")
    core = {name: _sigma(f"{name}-proof", name) for name in ("linux", "macos", "windows")}
    left_out = [
        _sigma("medium-proof", "windows", level="medium"),
        _sigma("new-proof", "windows", status="experimental"),
        _sigma("cloud-proof", "aws"),
    ]
    files = [UpstreamFile(f"{n}.yml", body) for n, body in enumerate([*core.values(), *left_out])]
    parsed = parse_tree(Upstream("1", tuple(files)), bench.app.state.feed_types["sigma"])
    items = catalogue_change(parsed, {}, edited=()).writes
    assert len(items) == len(files)
    feed = bench.crud.get("feeds", "sigmahq")
    fetched = {**Feed.model_validate(feed).origin, "revision": "1"}
    bench.crud.put_many(
        [
            ("feeds", "sigmahq", {**feed, "trial": {"days": 0, "max_a_day": 100}}),
            ("catalogue", "sigmahq/_fetch", fetched),
            *(("catalogue", f"sigmahq/{name}", item.to_doc()) for name, item in items.items()),
        ],
        "admin",
        "cfg: fetched",
    )

    made = pass_now(bench.app)

    assert made.state is PassState.DONE, made.detail
    own = {"compliance-checks", "compliance-not-checked"}
    assert set(bench.crud.list("hunts")) == own | {f"feeds_{name}" for name in core}
    ran = {
        (rule["origin"]["source"], rule["origin"]["item"])
        for rule in (bench.crud.get("rules", name) for name in bench.crud.list("rules"))
        # The pack's own rules come from no feed.
        if rule.get("origin")
    }
    assert ran == {(name, _sigma_id(f"{name}-proof")) for name in core}
