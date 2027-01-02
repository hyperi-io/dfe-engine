#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_pack_routes/test_after_commit.py
#  Purpose:      The pass that brings tables, topics, apps, hunts and the console into step
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What a pack's commit leaves to do is found from main, so a pass cut short is finished later."""

import shutil
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dfe_engine.api.deps import _registries
from dfe_engine.api.v1 import packs as packs_module
from dfe_engine.api.v1 import sources as sources_module
from dfe_engine.appmgmt import AppInstance, derived, instances
from dfe_engine.gitcrud import GitCrud
from dfe_engine.gitcrud.engine import ConcurrencyConflictError, DeployRepoBusyError
from dfe_engine.gitops.repo import GitopsRepo, GitopsUnavailableError
from dfe_engine.governance.ch.models import org_user_name
from dfe_engine.hunts.rule_creation_service import RuleCreationService
from dfe_engine.source.models import landing_topic
from dfe_engine.yaml_utils import yaml_dump, yaml_dump_string, yaml_load
from tests.unit.test_api.test_pack_routes.conftest import (
    BAKERY,
    SETTINGS,
    TELCO,
    Backends,
    Bench,
    RecordingForge,
    content,
    edit,
)
from tests.unit.test_hyperdx.fake_hyperdx import FakeHyperDX

pytestmark = [pytest.mark.unit, pytest.mark.requires_schemas]

BOTH = ["deliveries@1.0.0", "oven-temps@1.0.0"]
BAKERY_SOURCES = ["deliveries", "oven-temps"]
REBUILD = sources_module._rebuild_all_sources
FETCHER_OVERLAY = "values/dfe-fetcher-bgp-updates-values.yaml"


def _applied(bench: Bench, pack: str, kind: str = "sources") -> dict[str, bool | None]:
    return {o["name"]: o["applied"] for o in bench.get(pack)["objects"] if o["kind"] == kind}


def _another_table(folder: Path) -> None:
    """Give the ovens' table another shape, which is another version of the source."""
    schema = {"meta_schema": "meta/syslog", "meta_schema_version": "1.0.0", "ttl_days": 7}
    edit(folder / "sources" / "oven-temps.yaml", schema=schema)


# -- Tables ----------------------------------------------------


def test_a_pass_makes_each_table_once(bench: Bench, backends: Backends) -> None:
    pending = bench.install(BAKERY)["sources_pending"]
    before = _applied(bench, BAKERY)

    first, second = bench.settle(), bench.settle()

    assert (pending, before) == (
        ["deliveries", "oven-temps"],
        {"deliveries": False, "oven-temps": False},
    )
    assert (sorted(first.deployed), first.errors) == (BOTH, [])
    assert (second.deployed, sorted(backends.deployed)) == ([], BOTH)
    assert _applied(bench, BAKERY) == {"deliveries": True, "oven-temps": True}


def test_a_table_that_fails_is_reported_and_made_by_a_later_pass(
    bench: Bench, backends: Backends
) -> None:
    bench.install(BAKERY)
    backends.refused.add("oven-temps")

    bench.settle()

    assert _applied(bench, BAKERY) == {"deliveries": True, "oven-temps": False}
    unfinished = bench.get(BAKERY)["unfinished"]
    assert [reason.split(":")[0] for reason in unfinished] == ["oven-temps@1.0.0"]

    backends.refused.clear()
    bench.settle()

    assert _applied(bench, BAKERY) == {"deliveries": True, "oven-temps": True}
    assert bench.get(BAKERY)["unfinished"] == []


def test_a_deploy_that_waited_never_undoes_a_newer_version(
    bench: Bench, backends: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.install(BAKERY)
    bench.ship(BAKERY, "1.1.0", _another_table)
    bench.ok(bench.act(BAKERY, "update"))
    history = bench.commits()

    # Found due before the update, and run once the update let go of the write turn.
    stale = [sources_module.SourceWork(deploys=[("oven-temps", "1.0.0")])]
    monkeypatch.setattr(sources_module, "source_work", lambda *_args: stale.pop())
    outcome = bench.settle()

    assert (stale, outcome.deployed, backends.deployed) == ([], [], [])
    assert bench.crud.get("sources", "oven-temps")["deployed_version"] == "2.0.0"
    assert bench.commits() == history


def test_a_deploy_main_moves_past_as_it_runs_never_writes_its_version_back(
    bench: Bench, backends: Backends
) -> None:
    bench.install(BAKERY)
    bench.ship(BAKERY, "1.1.0", _another_table)
    newer: list[dict[str, Any]] = []

    def update(name: str) -> None:
        # Another replica's commit, which this one's write turn doesn't hold back.
        if name == "oven-temps" and not newer:
            doc = bench.crud.get("sources", name)
            versions = {**doc["versions"], "2.0.0": doc["versions"]["1.0.0"]}
            newer.append({**doc, "versions": versions, "current": "2.0.0"})
            newer[0]["deployed_version"] = "2.0.0"
            bench.crud.put("sources", name, newer[0], "another replica")

    backends.meanwhile = update

    bench.settle()

    assert backends.deployed.count("oven-temps@1.0.0") == 1
    assert bench.crud.get("sources", "oven-temps")["deployed_version"] == "2.0.0"
    assert bench.settle().deployed == ["oven-temps@2.0.0"]


def test_a_deploy_cut_short_before_it_was_applied_is_due_again(
    bench: Bench, backends: Backends
) -> None:
    bench.install(BAKERY)
    bench.settle()
    doc = bench.store.load_deploy_document("oven-temps")
    assert doc is not None
    result = doc.versions["1.0.0"].model_copy(update={"applied": False})
    source = _registries["source"].get_source("oven-temps")
    bench.store.save_deploy(result, source, deployed=True)

    assert _applied(bench, BAKERY) == {"deliveries": True, "oven-temps": False}
    assert bench.settle().deployed == ["oven-temps@1.0.0"]


def test_a_record_that_cannot_be_read_holds_up_no_other_source(
    bench: Bench, backends: Backends
) -> None:
    bench.store.deploys_dir.mkdir(parents=True, exist_ok=True)
    # Main has the first and not the second.
    for name in ("deliveries", "torn"):
        (bench.store.deploys_dir / f"{name}.yaml").write_text("- a", encoding="utf-8")
    bench.install(BAKERY)

    first = bench.settle()

    assert (first.deployed, first.deleted) == (["oven-temps@1.0.0"], ["torn"])
    assert bench.get(BAKERY)["unfinished"] == ["deliveries: its deploy record can't be read"]


def test_a_held_update_that_moves_no_table_waits_for_none(bench: Bench, backends: Backends) -> None:
    bench.install(BAKERY)
    bench.settle()
    bench.hold()

    held = bench.act(BAKERY, "update", {"parameters": {"min_celsius": 200}})

    assert (held.status_code, held.json()["sources_pending"]) == (202, [])


def test_a_change_that_lands_never_answers_with_a_fault_of_the_deploy_records(bench: Bench) -> None:
    bench.install(BAKERY)
    plans = bench.store.plans_dir
    shutil.rmtree(plans)
    plans.write_text("")

    bench.ok(bench.act(BAKERY, "remove"))
    head = bench.crud.head_revision()
    body = {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]}

    assert bench.act(BAKERY, "install", body).status_code == 500
    assert bench.crud.head_revision() == head


# -- Take-downs ------------------------------------------------


def test_a_pass_that_cannot_reach_the_remote_changes_nothing(
    bench: Bench, backends: Backends, console: FakeHyperDX
) -> None:
    bench.install(BAKERY)
    bench.settle()
    bench.ok(bench.act(BAKERY, "remove"))
    away = bench.remote.with_name("away.git")
    bench.remote.rename(away)

    outcome = bench.settle()

    assert outcome.waiting == ["the deploy repo's remote didn't answer"]
    assert (sorted(console.sources), list(console.packs)) == (BAKERY_SOURCES, [BAKERY])

    away.rename(bench.remote)
    assert bench.settle().deleted == BAKERY_SOURCES
    assert (console.sources, console.packs) == ({}, {})
    # A topic holds data, as a table does.
    assert backends.removed == []


def test_a_source_another_replica_brings_back_keeps_its_search_entry(
    bench: Bench,
    backends: Backends,
    console: FakeHyperDX,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    bench.install(BAKERY)
    bench.settle()
    stored = "config/sources/deliveries.yaml"
    held = (bench.crud.repo_path / stored).read_text(encoding="utf-8")
    bench.ok(bench.act(BAKERY, "remove"))
    real = sources_module.source_work

    def raced(*args: Any) -> Any:
        found = real(*args)
        replica = GitopsRepo(
            local_path=str(tmp_path / "replica"),
            repo_url=str(bench.remote),
            branch=bench.app.state.settings.gitops.branch,
            push=True,
        )
        replica.ensure()
        replica.publish({stored: held}, "installed again elsewhere")
        return found

    with monkeypatch.context() as patch:
        patch.setattr(sources_module, "source_work", raced)
        outcome = bench.settle()

    assert outcome.deleted == ["oven-temps"]
    assert list(console.sources) == ["deliveries"]


def test_a_take_down_cut_short_leaves_a_reinstalled_source_to_deploy(
    bench: Bench, backends: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.install(BAKERY)
    bench.settle()
    bench.ok(bench.act(BAKERY, "remove"))

    async def stopped(*_args: Any) -> Any:
        raise RuntimeError("the engine stopped")

    with monkeypatch.context() as patch:
        patch.setattr(sources_module, "_remove_hyperdx_source", stopped)
        bench.settle()
    # The same version of the same tables.
    bench.install(BAKERY)

    assert sorted(bench.settle().deployed) == BOTH


def test_an_all_sources_that_did_not_rebuild_is_rebuilt_by_the_next_pass(
    bench: Bench, backends: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sources_module, "_rebuild_all_sources", REBUILD)
    works, asked = [False], []

    def rebuild(*, changed: list[str], **_kwargs: Any) -> int | None:
        asked.append(changed)
        return 1 if works[0] else None

    monkeypatch.setattr("dfe_engine.clickhouse.all_sources.try_rebuild_all_sources", rebuild)
    bench.install(BAKERY)

    assert "all_sources: not rebuilt yet" in bench.settle().waiting

    works[0] = True
    asked.clear()
    assert (bench.settle().waiting, len(asked)) == ([], 1)
    assert (bench.settle().waiting, len(asked)) == ([], 1)


@pytest.mark.parametrize("held", [False, True], ids=["direct", "reviewed"])
def test_a_removal_that_fails_is_finished_by_a_later_pass_and_keeps_its_topics(
    bench: Bench,
    backends: Backends,
    console: FakeHyperDX,
    monkeypatch: pytest.MonkeyPatch,
    held: bool,
) -> None:
    audited: list[str] = []
    monkeypatch.setattr(
        sources_module,
        "audit_resource_change",
        lambda _by, _kind, name, what, *_details: (
            audited.append(name) if what == "deleted" else None
        ),
    )
    monkeypatch.setattr("dfe_engine.kafka.topics.topics_managed", lambda _settings: True)
    bench.install(BAKERY)
    bench.settle()
    if held:
        bench.hold()

    removed = bench.act(BAKERY, "remove").json()
    if held:
        assert bench.settle().deleted == []
        assert sorted(console.sources) == BAKERY_SOURCES
        bench.merge(removed["review_branch"])
    console.reachable = False
    bench.settle()

    assert removed["sources_removing"] == BAKERY_SOURCES
    assert removed["topics_left"] == [landing_topic(name) for name in BAKERY_SOURCES]
    waiting = [f"{name} delete: its Search entry is still there" for name in BAKERY_SOURCES]
    assert bench.get(BAKERY)["unfinished"][:2] == waiting
    assert audited == []

    console.reachable = True
    bench.settle()

    assert (console.sources, backends.removed) == ({}, [])
    assert not set(bench.store.recorded_names()) & set(BAKERY_SOURCES)
    assert bench.get(BAKERY)["unfinished"] == []
    assert audited == BAKERY_SOURCES


def test_a_source_that_returns_before_its_take_down_gets_its_own_table(
    bench: Bench, backends: Backends
) -> None:
    bench.install(BAKERY)
    bench.settle()
    bench.ok(bench.act(BAKERY, "remove"))
    # Another table under the version number the first install had.
    bench.ship(BAKERY, "3.0.0", _another_table)
    bench.install(BAKERY)

    outcome = bench.settle()

    assert outcome.deployed == ["oven-temps@1.0.0"]
    assert backends.removed == []


class _Refused(GitCrud):
    """A real deploy repo that refuses each change of several objects as moved."""

    def put_many(self, *args: Any, **kwargs: Any) -> Any:
        raise ConcurrencyConflictError("packs", BAKERY, {}, None)


def test_a_removal_that_was_not_committed_takes_nothing_down(
    bench: Bench, backends: Backends
) -> None:
    bench.install(BAKERY)
    bench.settle()
    real = bench.crud
    bench.app.state.gitcrud = _Refused(registry=real.registry, repo=real.repo)
    refused = bench.act(BAKERY, "remove")
    bench.app.state.gitcrud = real

    bench.settle()

    assert (refused.status_code, refused.json()["code"]) == (409, "conflict")
    assert backends.removed == []
    assert _applied(bench, BAKERY) == {"deliveries": True, "oven-temps": True}


# -- Apps ------------------------------------------------------


def _receiver(bench: Bench) -> AppInstance:
    """Run the receiver, whose rules follow every source, on Kubernetes."""
    bench.app.state.settings.deployment.target = "kubernetes"
    receiver = instances.instance_of("dfe-receiver", "default")
    bench.crud.put(
        instances.HELMVARS_CLASS, receiver.overlay_name, instances.initial_overlay(receiver), "op"
    )
    bench.settle()
    return receiver


def test_the_apps_come_and_go_with_the_packs_sources(bench: Bench, backends: Backends) -> None:
    receiver = _receiver(bench)
    before, rules = bench.files("values/"), instances.read_overlay(bench.crud, receiver)
    bench.install(TELCO)
    history = bench.commits()

    bench.settle()

    # The pack is one commit, and an overlay follows as each table is made.
    assert bench.files("values/") - before == {FETCHER_OVERLAY}
    assert history[0] == f"cfg({TELCO}): install pack 1.0.0"
    assert sorted(bench.commits()[: -len(history)]) == [
        "cfg(dfe-fetcher/bgp-updates): deploy instance",
        *["cfg(dfe-receiver/default): sync routing"] * 3,
    ]
    assert instances.read_overlay(bench.crud, receiver) != rules

    bench.ok(bench.act(TELCO, "remove"))
    bench.settle()

    assert bench.files("values/") == before
    assert instances.read_overlay(bench.crud, receiver) == rules


@pytest.mark.parametrize("scaled", [False, True], ids=["refused", "an-operator-was-first"])
def test_routing_that_could_not_follow_does_on_the_next_pass(
    bench: Bench, backends: Backends, monkeypatch: pytest.MonkeyPatch, scaled: bool
) -> None:
    receiver = _receiver(bench)

    def routing() -> Any:
        return instances.read_overlay(bench.crud, receiver)["config"]

    before = routing()
    bench.install(TELCO)
    bench.settle()
    routed = routing()
    # The source's own app goes with it, and the shared one follows in a pass.
    bench.ok(bench.act(TELCO, "remove"))
    assert FETCHER_OVERLAY not in bench.files("values/")
    real = derived.plan

    def raced(gc, *args: Any, **kwargs: Any) -> Any:
        planned = real(gc, *args, **kwargs)
        if not scaled:
            raise RuntimeError("the deploy repo is away")
        # Another replica's commit, between the plan and the first write of it.
        overlay = {**instances.read_overlay(gc, receiver), "replicaCount": 7}
        gc.put(instances.HELMVARS_CLASS, receiver.overlay_name, overlay, "another replica")
        return planned

    with monkeypatch.context() as racing:
        racing.setattr(derived, "plan", raced)
        bench.settle()

    assert routing() == routed != before
    assert [reason.split(":")[0] for reason in bench.get(TELCO)["unfinished"]] == ["apps"]

    # No source is left to take down, so main alone says the routing has to go.
    assert bench.settle().deleted == []
    assert routing() == before
    assert bench.get(TELCO)["unfinished"] == []
    if scaled:
        assert instances.read_overlay(bench.crud, receiver)["replicaCount"] == 7


@pytest.mark.parametrize(
    ("table", "routed"), [(True, True), (None, True), (False, False)], ids=["there", "down", "gone"]
)
def test_a_source_with_no_deploy_record_keeps_its_routing_while_it_may_have_a_table(
    bench: Bench,
    backends: Backends,
    monkeypatch: pytest.MonkeyPatch,
    table: bool | None,
    routed: bool,
) -> None:
    receiver = _receiver(bench)
    bench.install(BAKERY)
    bench.settle()
    before = instances.read_overlay(bench.crud, receiver)
    bench.store.delete_source_records("deliveries")
    backends.refused.add("deliveries")

    def looked_up(*_args: Any) -> bool:
        if table is None:
            raise ConnectionError("no ClickHouse")
        return table

    monkeypatch.setattr(sources_module, "table_exists", looked_up)

    outcome = bench.settle()

    after = instances.read_overlay(bench.crud, receiver)
    assert ("deliveries" in str(before), "deliveries" in str(after)) == (True, routed)
    unsure = "apps: source deliveries: its table can't be looked up"
    assert (unsure in outcome.waiting) is (table is None)


# -- Hunts -----------------------------------------------------


@pytest.mark.parametrize("fenced", [True, False])
def test_the_runner_hears_of_a_packs_hunts_once_a_change(
    bench: Bench, backends: Backends, monkeypatch: pytest.MonkeyPatch, fenced: bool
) -> None:
    monkeypatch.setattr(RuleCreationService, "fence_targets", lambda *_args: fenced)
    content("hunts/cold-oven.yaml", global_target_table_name="dfe.cold_hits")(bench)
    heard: list[Any] = []
    monkeypatch.setattr(_registries["hunt_configs"], "_on_change", heard.append)

    def told() -> int:
        heard.clear()
        bench.settle()
        bench.settle()
        return len(heard)

    counts = [told()]
    bench.install(BAKERY)
    counts.append(told())
    bench.ok(bench.act(BAKERY, "update", {"orgs": ["org_b"]}))
    counts.append(told())
    bench.ok(bench.act(BAKERY, "remove"))
    counts.append(told())

    assert counts == [0, 1, 1, 1]


def test_a_results_table_is_fenced_until_it_works_and_one_hunt_stops_no_pack(
    bench: Bench, backends: Backends, console: FakeHyperDX, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[set[tuple[str, str]]] = []
    works: list[bool] = [False, True, True]

    def fence(_self: Any, targets: Iterable[tuple[str, str]]) -> bool:
        asked.append(set(targets))
        return works.pop(0)

    monkeypatch.setattr(RuleCreationService, "fence_targets", fence)
    content("hunts/cold-oven.yaml", global_target_table_name="dfe.cold_hits")(bench)
    bench.install(BAKERY)
    # The runner reads a rule given by its name alone, as a hand edit may give it.
    hunt = {**bench.crud.get("hunts", "cold-oven"), "rules": ["cold-oven"]}
    bench.crud.put("hunts", "cold-oven", hunt, "operator")

    bench.settle()
    unfinished, shown = bench.get(BAKERY)["unfinished"], list(console.packs)
    for _ in range(2):
        bench.settle()

    assert unfinished == ["hunts/cold-oven: its results table has no tenant policy yet"]
    assert shown == [BAKERY]
    assert asked == [{("dfe", "cold_hits")}] * 2
    assert bench.get(BAKERY)["unfinished"] == []

    # An operator then points the hunt at another table.
    moved = {**bench.crud.get("hunts", "cold-oven"), "global_target_table_name": "dfe.other_hits"}
    bench.crud.put("hunts", "cold-oven", moved, "operator")
    bench.settle()
    assert asked[2:] == [{("dfe", "other_hits")}]


def test_a_merged_review_is_followed_as_a_direct_commit_is(
    bench: Bench,
    forge: RecordingForge,
    backends: Backends,
    console: FakeHyperDX,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heard: list[Any] = []
    monkeypatch.setattr(_registries["hunt_configs"], "_on_change", heard.append)
    held = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    bench.settle()
    assert (held.status_code, heard, console.packs) == (202, [], {})

    bench.merge(held.json()["review_branch"])
    bench.settle()

    assert (len(heard), list(console.packs)) == (1, [BAKERY])


# -- Console ---------------------------------------------------


def test_the_console_gets_the_packs_content_for_the_teams_of_its_orgs(
    bench: Bench, backends: Backends, console: FakeHyperDX
) -> None:
    bench.install(BAKERY, orgs=["org_b"])
    assert console.packs == {}

    bench.settle()
    bench.settle()

    sent = console.packs[BAKERY]
    assert sent["teams"] == [org_user_name("org_b")]
    assert [(o["kind"], o["name"]) for o in sent["objects"]] == [
        ("dashboard", "ovens"),
        ("search", "late-deliveries"),
    ]
    assert sent["objects"][0]["spec"]["tiles"][0]["config"]["name"].endswith("against 180")
    shipped = yaml_load(bench.packs / BAKERY / "console" / "searches" / "late-deliveries.yaml")
    assert sent["objects"][1]["spec"] == shipped
    assert console.pack_changes == [f"put {BAKERY}"]
    assert _applied(bench, BAKERY, "console/dashboards") == {"ovens": True}

    bench.ok(bench.act(BAKERY, "update", {"orgs": ["org_a"]}))
    assert _applied(bench, BAKERY, "console/dashboards") == {"ovens": False}
    bench.settle()
    assert console.packs[BAKERY]["teams"] == [org_user_name("org_a")]

    bench.ok(bench.act(BAKERY, "remove"))
    bench.settle()
    assert console.packs == {}


def _another_pack(bench: Bench) -> None:
    """Ship and install a pack of one search, whose name sorts after the bakery's."""
    folder = bench.packs / "cafe"
    (folder / "console" / "searches").mkdir(parents=True)
    search = {"name": "Every row", "source": "main", "where": ""}
    yaml_dump(search, folder / "console" / "searches" / "rows.yaml")
    base = yaml_load(bench.packs / BAKERY / "pack.yaml")
    yaml_dump({**base, "name": "cafe", "parameters": {}}, folder / "pack.yaml")
    bench.install("cafe")


def _down(console: FakeHyperDX) -> None:
    console.reachable = False


def _refusing(console: FakeHyperDX) -> None:
    console.refused_objects = {"ovens"}


def _failing(console: FakeHyperDX) -> None:
    console.failing_packs = {BAKERY}


_NOT_TAKEN = f"console: it didn't take the change to pack {BAKERY!r}"


@pytest.mark.parametrize(
    ("fault", "others", "reason", "kept"),
    [
        (_down, False, "console: it didn't answer", "console: it didn't answer"),
        (
            _refusing,
            True,
            f"console: dashboard ovens of pack {BAKERY!r} on {org_user_name('org_a')}: refused",
            f"console: dashboard ovens of pack {BAKERY!r} on {org_user_name('org_a')}: refused",
        ),
        (_failing, True, _NOT_TAKEN, _NOT_TAKEN),
    ],
    ids=["down", "refuses-one", "fails-one-pack"],
)
def test_what_the_console_did_not_take_is_named_and_tried_again(
    bench: Bench,
    backends: Backends,
    console: FakeHyperDX,
    fault: Callable[[FakeHyperDX], None],
    others: bool,
    reason: str,
    kept: str,
) -> None:
    def mend() -> None:
        console.reachable, console.refused_objects, console.failing_packs = True, set(), set()
        # The engine's registration sends each deployed source again.
        console.sources |= {"deliveries": {}, "oven-temps": {}}

    bench.install(BAKERY)
    _another_pack(bench)
    fault(console)
    bench.settle()

    assert _applied(bench, BAKERY, "console/dashboards") == {"ovens": False}
    # One pack's fault is that pack's.
    assert _applied(bench, "cafe", "console/searches") == {"rows": others}
    assert reason in bench.get(BAKERY)["unfinished"]

    mend()
    bench.settle()
    assert _applied(bench, BAKERY, "console/dashboards") == {"ovens": True}
    assert [o["name"] for o in console.packs[BAKERY]["objects"]] == ["ovens", "late-deliveries"]
    assert bench.get(BAKERY)["unfinished"] == []

    bench.ok(bench.act(BAKERY, "remove"))
    fault(console)
    bench.settle()
    assert BAKERY in console.packs
    assert kept in bench.get(BAKERY)["unfinished"]

    mend()
    bench.settle()
    assert list(console.packs) == ["cafe"]


@pytest.mark.parametrize(
    "broken",
    [
        lambda _whole: "a: [",
        lambda whole: yaml_dump_string({**whole, "console": []}),
        lambda whole: yaml_dump_string(
            {**whole, "console": [{**held, "kind": "dashboard"} for held in whole["console"]]}
        ),
        lambda whole: yaml_dump_string(
            {
                **whole,
                "console": [
                    {**held, "doc": {**held["doc"], "marks": {1: "a", "b": 2}}}
                    for held in whole["console"]
                ],
            }
        ),
    ],
    ids=["not-yaml", "cut-short", "another-kind", "keys-of-two-types"],
)
def test_the_console_keeps_a_pack_whose_record_broke(
    bench: Bench,
    backends: Backends,
    console: FakeHyperDX,
    broken: Callable[[dict[str, Any]], str],
) -> None:
    bench.install(BAKERY)
    bench.settle()
    whole = bench.crud.get("packs", BAKERY)
    bench.crud.repo.publish({f"packs/{BAKERY}.yaml": broken(whole)}, "hand edit")

    bench.settle()

    assert list(console.packs) == [BAKERY]
    assert any(f"packs/{BAKERY}.yaml" in reason for reason in bench.get(BAKERY)["unfinished"])


def test_a_console_name_no_pack_can_have_is_left_alone(
    bench: Bench, backends: Backends, console: FakeHyperDX
) -> None:
    bench.install(BAKERY)
    bench.settle()
    console.pack_changes.clear()
    # Put in a URL's path, it is the pack that is wanted.
    odd = f"x/../{BAKERY}"
    console.packs[odd] = {"digest": "", "applied": True, "objects": [], "teams": []}

    bench.settle()

    assert (console.pack_changes, set(console.packs)) == ([], {BAKERY, odd})


@pytest.mark.parametrize("fault", ["remote-away", "back-on-main", "not-a-file"])
def test_the_console_keeps_a_pack_main_may_still_have(
    bench: Bench,
    backends: Backends,
    console: FakeHyperDX,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    bench.install(BAKERY)
    bench.settle()
    record = bench.crud.get("packs", BAKERY)
    path = bench.crud.repo_path / f"packs/{BAKERY}.yaml"
    away = bench.remote.with_name("away.git")
    if fault != "not-a-file":
        bench.ok(bench.act(BAKERY, "remove"))
    else:
        path.unlink()
        path.symlink_to("nowhere")
    listed, deleted = console.list_packs, []

    async def meanwhile() -> Any:
        found = await listed()
        if fault == "remote-away":
            bench.remote.rename(away)
        elif fault == "back-on-main":
            bench.crud.put("packs", BAKERY, record, "another engine")
        return found

    async def delete(name: str) -> list[dict[str, Any]]:
        deleted.append(name)
        return []

    monkeypatch.setattr(console, "list_packs", meanwhile)
    monkeypatch.setattr(console, "delete_pack", delete)

    outcome = bench.settle()

    assert (deleted, list(console.packs)) == ([], [BAKERY])
    behind = "console: the deploy repo's remote didn't answer"
    assert (behind in outcome.waiting) is (fault == "remote-away")


def test_a_pack_installed_again_as_the_console_drops_it_is_put_back(
    bench: Bench, backends: Backends, console: FakeHyperDX, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.install(BAKERY)
    bench.settle()
    record = bench.crud.get("packs", BAKERY)
    bench.ok(bench.act(BAKERY, "remove"))
    delete = console.delete_pack

    async def meanwhile(name: str) -> Any:
        bench.crud.put("packs", BAKERY, record, "another engine")
        return await delete(name)

    monkeypatch.setattr(console, "delete_pack", meanwhile)

    bench.settle()

    assert list(console.packs) == [BAKERY]


def test_no_change_or_pass_waits_on_the_deploy_repo_on_the_event_loop(
    bench: Bench, backends: Backends, console: FakeHyperDX, monkeypatch: pytest.MonkeyPatch
) -> None:
    portal, repo = bench.client.portal, bench.crud.repo
    assert portal is not None
    ran_on: dict[str, set[int]] = {"read_locked": set(), "publish": set(), "follow_remote": set()}

    def noted(name: str) -> None:
        real = getattr(repo, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            ran_on[name].add(threading.get_ident())
            return real(*args, **kwargs)

        monkeypatch.setattr(repo, name, call)

    for name in ran_on:
        noted(name)

    bench.install(BAKERY)
    bench.settle()
    bench.ok(bench.act(BAKERY, "remove"))
    bench.settle()

    assert all(ran_on.values())
    assert portal.call(threading.get_ident) not in set().union(*ran_on.values())


def test_the_engine_runs_the_pass_by_itself_after_a_commit(running_bench: Bench) -> None:
    bench = running_bench
    console = bench.app.state.hyperdx_client = FakeHyperDX()
    trigger = bench.app.state.merged_deploy_converge
    # The run every start makes is over, and the timer's next is an hour away.
    assert bench.app.state.settings.gitops.converge_interval_seconds == 3600
    assert trigger.wait_idle(30)

    # ClickHouse is down, so the pass has errors and the console still gets its half.
    bench.install(BAKERY)

    for _ in range(300):
        if BAKERY in console.packs:
            break
        trigger.wait_idle(0.1)
    assert BAKERY in console.packs


@pytest.mark.parametrize(
    "raised",
    [GitopsUnavailableError("no answer"), DeployRepoBusyError("busy")],
    ids=["remote-down", "repo-busy"],
)
def test_an_install_answers_though_a_gone_org_cant_be_taken_off(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, raised: Exception
) -> None:
    def refuse(**_kwargs: Any) -> None:
        raise raised

    refreshed: list[Any] = []
    asked: list[bool] = []
    trigger = SimpleNamespace(request=lambda: asked.append(True))

    # Undone before the app shuts down, which closes the real trigger.
    with monkeypatch.context() as patch:
        patch.setattr(packs_module, "take_gone_orgs_off_packs", refuse)
        patch.setattr(packs_module, "refresh_pushed", lambda *args: refreshed.append(args))
        patch.setattr(bench.app.state, "merged_deploy_converge", trigger)
        answer = bench.install(BAKERY)

    assert "may still be named on it" in answer["warnings"][-1]
    assert (len(refreshed), asked[-1:]) == (1, [True])
