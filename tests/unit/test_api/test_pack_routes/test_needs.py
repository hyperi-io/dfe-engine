#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_pack_routes/test_needs.py
#  Purpose:      The apps a pack needs, its console content and its secrets
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What a pack asks of the DFE it is installed in, and what it may not bring along."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request

from dfe_engine.api.pack_apps import PackApps
from dfe_engine.appmgmt import instances
from dfe_engine.appmgmt.seed_instances import SEED_INSTANCE
from dfe_engine.gitcrud.engine import set_path
from dfe_engine.gitcrud.staged import StagedCrud
from dfe_engine.orgs.ingest_credentials import IngestCredential
from dfe_engine.packs.change import PackChangeError
from dfe_engine.packs.manifest import AppNeed
from dfe_engine.yaml_utils import yaml_dump, yaml_dump_string, yaml_load
from tests.support.deploy_remote import remote_blobs, write_meanwhile
from tests.support.held_callers import caller_in_group, define_role
from tests.support.receiver_contract import mount_loader_with_no_queue
from tests.unit.test_api.test_pack_routes.conftest import (
    BAKERY,
    PACK_FILES,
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

ARCHIVER = "helmvars/dfe-archiver-default-values"
NEEDS_ARCHIVER = {"apps": [{"app": "dfe-archiver"}]}
DELIVERIES = "sources/deliveries.yaml"
CRATES = "sources/crates.yaml"


def _kubernetes(bench: Bench, *, pinned: str = "dfe-archiver,dfe-receiver") -> None:
    deployment = bench.app.state.settings.deployment
    deployment.target, deployment.pinned_charts = "kubernetes", pinned


def _grocer(bench: Bench) -> None:
    """Ship a second pack that needs the archiver too."""
    folder = bench.packs / "grocer"
    source = yaml_load(bench.packs / BAKERY / DELIVERIES)
    match = {**source["match"], "value": "veg"}
    (folder / "sources").mkdir(parents=True)
    yaml_dump({**source, "source": "veg", "match": match}, folder / "sources" / "veg.yaml")
    base = yaml_load(bench.packs / BAKERY / "pack.yaml")
    yaml_dump(
        {**base, "name": "grocer", "parameters": {}, "needs": NEEDS_ARCHIVER}, folder / "pack.yaml"
    )


# -- Apps ------------------------------------------------------


@pytest.mark.parametrize("profile", ["single", "docker-slim"])
def test_a_stack_wide_app_comes_with_the_pack_and_goes_with_it(bench: Bench, profile: str) -> None:
    _kubernetes(bench)
    bench.app.state.settings.deployment.profile = profile
    # The pack's own source needs the app, before the pack is there and until it is gone.
    content(DELIVERIES, archive=True)(bench)
    manifest(needs=NEEDS_ARCHIVER)(bench)
    before, history = bench.files("values/"), bench.commits()

    installed = bench.install(BAKERY)

    assert actions(installed)[ARCHIVER] == "create"
    assert bench.files("values/") - before == {"values/dfe-archiver-default-values.yaml"}
    # The overlay is in the pack's own commit, not in one that follows it.
    assert bench.commits() == [f"cfg({BAKERY}): install pack 1.0.0", *history]
    overlay = bench.crud.get("helmvars", "dfe-archiver-default-values")
    assert overlay["deploy"] == {"service": "dfe-archiver", "instance": "default"}
    assert bench.states(BAKERY)[ARCHIVER] == "installed"

    removed = bench.ok(bench.act(BAKERY, "remove"))
    assert actions(removed)[ARCHIVER] == "delete"
    assert bench.files("values/") == before


def _a_site_is_stored(bench: Bench) -> None:
    relay = {"writes": [{"org": "org_a", "sources": ["dns"]}]}
    site = {"name": "north", "org": "org_a", "listeners": ["http"], "relay": relay}
    bench.app.state.org_registry.ingest_credentials.put(IngestCredential.model_validate(site))


@pytest.mark.parametrize(
    ("change", "after_the_plan"),
    [("plan", False), ("install", False), ("install", True)],
    ids=["plan", "install", "a-site-stored-after-the-plan"],
)
def test_an_app_that_could_lose_a_remote_sites_records_is_refused(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str, after_the_plan: bool
) -> None:
    _kubernetes(bench, pinned="dfe-loader")
    mount_loader_with_no_queue(monkeypatch, tmp_path / "contract")
    # Closed first, so storing the site commits nothing to the deploy repo.
    bench.app.state.org_registry.token_listeners.hold(["http"])
    if after_the_plan:
        # The plan judges the staged tree, and only the commit runs this.
        write_meanwhile(
            monkeypatch, bench.crud.repo, "_run_admit", lambda: _a_site_is_stored(bench)
        )
    else:
        _a_site_is_stored(bench)
    manifest(needs=_need("dfe-loader"))(bench)
    before = bench.crud.head_revision()

    refused = bench.act(BAKERY, change, {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    assert (refused.status_code, refused.json()["code"]) == (409, "relay_delivery_unsafe")
    assert "routing.dlq.enabled" in refused.json()["detail"]
    assert bench.crud.head_revision() == before


@pytest.mark.parametrize("change", ["plan", "install"])
def test_the_reason_goes_only_to_a_caller_who_may_list_a_site(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str
) -> None:
    _kubernetes(bench, pinned="dfe-loader")
    mount_loader_with_no_queue(monkeypatch, tmp_path / "contract")
    bench.app.state.org_registry.token_listeners.hold(["http"])
    _a_site_is_stored(bench)
    manifest(needs=_need("dfe-loader"))(bench)
    permissions = ["packs:*", "helmvars:*", "source:*", "governance:*", "rule:*", "hunt:*"]
    define_role(bench.app, "installer", permissions, scoped=False)
    ada = caller_in_group(
        bench.app, bench.app.state.settings, "ada", roles=["installer"], org_ids=[]
    )

    refused = replace(bench, client=ada, headers={}).act(
        BAKERY, change, {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]}
    )

    assert (refused.status_code, refused.json()["code"]) == (409, "setting_refused")
    assert "routing.dlq.enabled" in refused.json()["detail"]
    for word in ("relay", "remote site", "credential"):
        assert word not in refused.text


def test_a_fault_merged_by_hand_is_told_until_it_is_mended(bench: Bench) -> None:
    _kubernetes(bench, pinned="dfe-loader")
    _a_site_is_stored(bench)
    overlay = "values/dfe-loader-main-values.yaml"
    deploy = {"service": "dfe-loader", "instance": "main"}
    told = []

    for on in (False, True):
        doc = {"deploy": deploy, "config": {"routing": {"dlq": {"enabled": on}}}}
        damage(bench, overlay, yaml_dump_string(doc))
        waiting = bench.settle().waiting
        told.append("routing.dlq.enabled" in bench.app.state.relay_fault)
        assert "remote site" not in str(waiting)

    assert told == [True, False]


def test_an_app_already_there_is_not_the_packs(bench: Bench) -> None:
    _kubernetes(bench)
    mine = {"deploy": {"service": "dfe-archiver", "instance": "cold"}, "replicaCount": 3}
    bench.crud.put("helmvars", "dfe-archiver-cold-values", mine, "operator")
    manifest(needs=NEEDS_ARCHIVER)(bench)

    installed = bench.install(BAKERY)
    removed = bench.ok(bench.act(BAKERY, "remove"))

    assert not [ref for change in (installed, removed) for ref in actions(change) if "helm" in ref]
    assert bench.crud.get("helmvars", "dfe-archiver-cold-values")["replicaCount"] == 3


def _tuned(bench: Bench) -> None:
    overlay = bench.crud.get("helmvars", "dfe-archiver-default-values")
    bench.crud.put("helmvars", "dfe-archiver-default-values", {**overlay, "replicaCount": 4}, "op")


def _operators_archive(bench: Bench) -> None:
    source = yaml_load(bench.packs / BAKERY / DELIVERIES)
    body = {**source, "source": "mine", "archive": True, "match": {"field": "k", "value": "m"}}
    made = bench.client.post("/api/v1/sources", json=body, headers=bench.headers)
    assert made.status_code == 201, made.text
    stored = bench.crud.get("sources", "mine")
    bench.crud.put("sources", "mine", {**stored, "deployed_version": stored["current"]}, "op")


def _operators_undeployed_archive(bench: Bench) -> None:
    _operators_archive(bench)
    stored = bench.crud.get("sources", "mine")
    undeployed = {key: value for key, value in stored.items() if key != "deployed_version"}
    bench.crud.put("sources", "mine", undeployed, "op")


def _tuned_beside_the_routing(bench: Bench) -> None:
    overlay = bench.crud.get("helmvars", "dfe-archiver-default-values")
    config = {"kafka": {"group": "mine", "topics": ["compiled"]}}
    bench.crud.put("helmvars", "dfe-archiver-default-values", {**overlay, "config": config}, "op")


def _operators_direct_archive(bench: Bench) -> None:
    transport = bench.app.state.settings.transport
    transport.default, transport.bus_present = "direct", False
    _operators_archive(bench)


@pytest.mark.parametrize(
    "keeps",
    [
        _tuned,
        _tuned_beside_the_routing,
        _operators_archive,
        _operators_undeployed_archive,
        _operators_direct_archive,
    ],
    ids=["edited", "edited-config", "still-in-use", "not-deployed-yet", "in-use-with-no-broker"],
)
def test_an_app_an_operator_uses_stays(bench: Bench, keeps: Callable[[Bench], None]) -> None:
    _kubernetes(bench)
    manifest(needs=NEEDS_ARCHIVER)(bench)
    bench.install(BAKERY)
    keeps(bench)

    removed = bench.ok(bench.act(BAKERY, "remove"))

    assert actions(removed)[ARCHIVER] == "release"
    assert "values/dfe-archiver-default-values.yaml" in bench.files("values/")


@pytest.mark.parametrize("first", [BAKERY, "grocer"])
def test_an_app_two_packs_need_goes_with_the_last(bench: Bench, first: str) -> None:
    _kubernetes(bench)
    _grocer(bench)
    manifest(needs=NEEDS_ARCHIVER)(bench)
    bench.install(BAKERY)
    assert actions(bench.install("grocer"))[ARCHIVER] == "unchanged"
    last = "grocer" if first == BAKERY else BAKERY

    assert actions(bench.ok(bench.act(first, "remove")))[ARCHIVER] == "release"
    assert actions(bench.ok(bench.act(last, "remove")))[ARCHIVER] == "delete"
    assert bench.files("values/dfe-archiver") == set()


def test_an_update_that_no_longer_needs_an_app_drops_it(bench: Bench) -> None:
    _kubernetes(bench)
    manifest(needs=NEEDS_ARCHIVER)(bench)
    bench.install(BAKERY)
    bench.ship(BAKERY, "1.1.0")
    manifest(needs={})(bench)

    updated = bench.ok(bench.act(BAKERY, "update"))

    assert actions(updated)[ARCHIVER] == "delete"


def test_an_update_never_takes_an_app_another_pack_needs(bench: Bench) -> None:
    _kubernetes(bench, pinned="")
    content(DELIVERIES, transform={"engine": "elastic"})(bench)
    bench.install(BAKERY)
    _grocer(bench)
    needs = {**_need("dfe-transform-elastic", "deliveries"), "packs": [BAKERY]}
    edit(bench.packs / "grocer" / "pack.yaml", needs=needs)
    bench.install("grocer")
    bench.ship(BAKERY, "1.1.0")
    content(DELIVERIES, transform=None)(bench)

    refused = bench.act(BAKERY, "update")

    assert (refused.status_code, refused.json()["code"]) == (409, "pack_in_use")
    assert "without dfe-transform-elastic, which pack 'grocer' needs" in refused.json()["detail"]
    assert refused.json()["objects"] == ["packs/grocer", "sources/deliveries"]


def _need(app: str, source: str | None = None) -> dict[str, Any]:
    need = {"app": app} if source is None else {"app": app, "source": source}
    return {"apps": [need]}


@pytest.mark.parametrize(
    ("needs", "pinned", "reason"),
    [
        (_need("dfe-toaster"), "", "dfe-toaster, which isn't in this DFE's app manifest"),
        (NEEDS_ARCHIVER, "dfe-receiver", "dfe-archiver, and this DFE pins no chart digest"),
        (_need("dfe-archiver", "deliveries"), "", "a need for dfe-archiver names no source"),
        (_need("dfe-fetcher"), "", "a need for dfe-fetcher names the source it runs for"),
        (_need("dfe-fetcher", "deliveries"), "", "sources/deliveries, which runs without it"),
        (_need("dfe-fetcher", "no-such"), "", "sources/no-such, which isn't there"),
        (_need("dfe-transform-elastic", "deliveries"), "", "which runs without it"),
    ],
)
def test_a_need_this_dfe_cannot_meet_is_named(
    bench: Bench, needs: dict[str, Any], pinned: str, reason: str
) -> None:
    _kubernetes(bench, pinned=pinned)
    manifest(needs=needs)(bench)
    before = bench.crud.head_revision()

    refused = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    assert (refused.status_code, refused.json()["code"]) == (409, "pack_needs_unmet")
    assert reason in refused.json()["detail"]
    assert bench.crud.head_revision() == before


@pytest.mark.parametrize(
    ("shipped", "idle"),
    [(True, "the source is disabled"), (False, "the source isn't deployed")],
    ids=["switched-off", "an-operators-not-deployed"],
)
def test_an_app_whose_source_runs_nothing_yet_is_a_warning(
    bench: Bench, shipped: bool, idle: str
) -> None:
    _kubernetes(bench, pinned="dfe-fetcher")
    fetcher = {"source_type": "crates_io", "config": {"crates": ["dfe-fetcher"]}}
    crates = {"source": "crates", "fetcher": fetcher, "schema": {"meta_schema": "meta/syslog"}}
    if shipped:
        yaml_dump({**crates, "enabled": False}, bench.packs / BAKERY / CRATES)
    else:
        made = bench.client.post("/api/v1/sources", json=crates, headers=bench.headers)
        assert made.status_code == 201, made.text
    manifest(needs=_need("dfe-fetcher", "crates"))(bench)

    installed = bench.install(BAKERY)

    assert installed["warnings"][:1] == [f"dfe-fetcher doesn't run for sources/crates: {idle}"]


@pytest.mark.parametrize(
    ("service", "change"),
    [
        ("dfe-transform-elastic", {"transform": {"engine": "elastic"}}),
        (
            "dfe-fetcher",
            {
                "match": None,
                "fetcher": {
                    "source_type": "crates_io",
                    "config": {"crates": ["dfe-fetcher"]},
                    "org": "org_a",
                },
            },
        ),
    ],
)
def test_an_app_a_source_brings_is_only_checked(
    bench: Bench, service: str, change: dict[str, Any]
) -> None:
    _kubernetes(bench, pinned="")
    content(DELIVERIES, **change)(bench)
    manifest(needs=_need(service, "deliveries"))(bench)
    (bench.packs / BAKERY / "console" / "searches" / "late-deliveries.yaml").unlink()

    installed = bench.install(BAKERY)

    assert not [ref for ref in actions(installed) if ref.startswith("helmvars/")]
    assert [w for w in installed["warnings"] if "which charts it pins" in w]


@pytest.mark.parametrize("running", [False, True], ids=["brought", "already-running"])
def test_a_dfe_that_names_no_pins_says_it_did_not_check(bench: Bench, running: bool) -> None:
    _kubernetes(bench, pinned="")
    if running:
        overlay = {"deploy": {"service": "dfe-archiver", "instance": "cold"}}
        bench.crud.put("helmvars", "dfe-archiver-cold-values", overlay, "operator")
    manifest(needs=NEEDS_ARCHIVER)(bench)

    warnings = bench.install(BAKERY)["warnings"]

    assert len([w for w in warnings if "which charts it pins" in w]) == 1


# -- Console ---------------------------------------------------


@pytest.mark.parametrize(
    ("relative", "change", "reason"),
    [
        ("dashboards/ovens.yaml", {"name": " "}, "it has no name"),
        ("dashboards/ovens.yaml", {"tiles": None}, "it has no list of tiles"),
        (
            "dashboards/ovens.yaml",
            {"tiles": [{"config": {"source": "oven-temps", "alert": {"threshold": 1}}}]},
            "a tile has an alert",
        ),
        (
            "dashboards/ovens.yaml",
            {"tiles": [{"config": {"source": "no-such"}}], "filters": [{"source": "nor-this"}]},
            "it reads sources/no-such, sources/nor-this, and the console has no such source",
        ),
        (
            "dashboards/ovens.yaml",
            {
                "tiles": [
                    {
                        "config": {
                            "source": "$picked",
                            "onClick": {"type": "search", "target": {"mode": "id", "id": "linked"}},
                        }
                    }
                ],
                "filters": [{"sources": ["one"], "appliesToSourceIds": ["two", "$other"]}],
            },
            "it reads sources/linked, sources/one, sources/two, and the console has no such source",
        ),
        ("searches/late-deliveries.yaml", {"source": None}, "it names no source"),
        (
            "searches/late-deliveries.yaml",
            {"source": " "},
            "the name of a source is blank or isn't text",
        ),
        (
            "searches/late-deliveries.yaml",
            {"source": 7},
            "the name of a source is blank or isn't text",
        ),
        ("searches/late-deliveries.yaml", {"source": "no-such"}, "it reads sources/no-such"),
        # Its rows are in the shared table, so the console is given no source of its own.
        ("searches/late-deliveries.yaml", {"source": "crates"}, "it reads sources/crates"),
    ],
)
def test_console_content_that_could_never_show_is_refused(
    bench: Bench, console: FakeHyperDX, relative: str, change: dict[str, Any], reason: str
) -> None:
    content(f"console/{relative}", **change)(bench)
    fetcher = {"source_type": "crates_io", "config": {"crates": ["dfe-fetcher"]}, "topic": "main"}
    yaml_dump({"source": "crates", "fetcher": fetcher}, bench.packs / BAKERY / CRATES)
    before = bench.crud.head_revision()

    refused = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")
    assert f"console/{Path(relative).with_suffix('')}: {reason}" in refused.json()["detail"]
    assert bench.crud.head_revision() == before


def test_the_name_of_a_source_reads_the_same_in_any_case(
    bench: Bench, backends: Backends, console: FakeHyperDX
) -> None:
    content("console/searches/late-deliveries.yaml", source="Deliveries")(bench)

    assert actions(bench.install(BAKERY))["console/searches/late-deliveries"] == "create"
    bench.settle()
    assert (console.packs[BAKERY]["applied"], bench.get(BAKERY)["unfinished"]) == (True, [])


def test_a_dfe_with_no_console_still_refuses_what_none_could_show(bench: Bench) -> None:
    installed = bench.install(BAKERY)
    content("console/searches/late-deliveries.yaml", source="no-such")(bench)
    manifest(version="1.1.0")(bench)

    refused = bench.act(BAKERY, "update")

    assert [
        warning
        for warning in installed["warnings"]
        if "dashboard service isn't deployed" in warning
    ]
    assert (refused.status_code, refused.json()["code"]) == (422, "pack_content_refused")


# -- Another pack's objects ------------------------------------


def _hot_rule(bench: Bench) -> None:
    rule = yaml_load(bench.packs / BAKERY / "rules" / "cold-oven.yaml")
    rule |= {"name": "hot-oven", "source": "veg", "where_clause": "_json.celsius = 400"}
    yaml_dump(rule, bench.packs / BAKERY / "rules" / "hot-oven.yaml")


@pytest.mark.parametrize(
    ("reads", "item"),
    [
        (_hot_rule, "rules/hot-oven"),
        (
            content("console/searches/late-deliveries.yaml", source="Veg"),
            "console/searches/late-deliveries",
        ),
    ],
    ids=["rule", "search"],
)
def test_a_pack_reads_another_packs_source_only_where_it_needs_that_pack(
    bench: Bench, console: FakeHyperDX, reads: Callable[[Bench], None], item: str
) -> None:
    _grocer(bench)
    edit(bench.packs / "grocer" / "pack.yaml", needs={})
    bench.install("grocer")
    reads(bench)

    refused = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    manifest(needs={"packs": ["grocer"]})(bench)
    bench.install(BAKERY)

    # The objects are the same, and the pack no longer needs the one it reads.
    manifest(needs={}, version="1.1.0")(bench)
    dropped = bench.act(BAKERY, "update")

    for answer in (refused, dropped):
        assert (answer.status_code, answer.json()["code"]) == (422, "pack_content_refused")
        detail = f"{item}: it reads sources/veg, which is of pack 'grocer'"
        assert detail in answer.json()["detail"]


def test_a_source_deleted_as_its_app_is_checked_is_an_unmet_need(bench: Bench) -> None:
    settings = bench.app.state.settings
    apps = PackApps(Request({"type": "http", "app": bench.app}), settings, StagedCrud(bench.crud))

    with pytest.raises(PackChangeError, match="it needs dfe-fetcher for 'gone'") as unmet:
        apps.not_running(AppNeed(app="dfe-fetcher", source="gone"))

    assert unmet.value.code == "pack_needs_unmet"


def test_an_app_for_another_packs_source_needs_that_pack(bench: Bench) -> None:
    _kubernetes(bench, pinned="")
    bench.install(TELCO)
    manifest(needs=_need("dfe-fetcher", "bgp-updates"))(bench)

    refused = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    manifest(needs={**_need("dfe-fetcher", "bgp-updates"), "packs": [TELCO]})(bench)
    bench.install(BAKERY)

    assert (refused.status_code, refused.json()["code"]) == (409, "pack_needs_unmet")
    assert "sources/bgp-updates, which is of pack 'demo-telco'" in refused.json()["detail"]


# -- Secrets ---------------------------------------------------


def _with_a_key(bench: Bench, env: str) -> None:
    """Have the delivery source run a transform that takes a key from its environment."""
    transform = {"engine": "elastic", "env": {"SHOP_API_KEY": env}}
    content(DELIVERIES, transform=transform)(bench)
    parameters = yaml_load(bench.packs / BAKERY / "pack.yaml")["parameters"]
    key = {"type": "string", "description": "The shop's key.", "secret": True}
    manifest(parameters={**parameters, "shop_key": key})(bench)


@pytest.mark.parametrize(
    ("env", "given", "reason"),
    [
        ("${shop_key}", "hunter2-hunter2", "it takes a reference to a secret"),
        ("hunter2-hunter2", "vault:kv/shop#key", "SHOP_API_KEY holds a literal credential"),
    ],
    ids=["given", "shipped"],
)
def test_a_secret_never_reaches_the_deploy_repo(
    bench: Bench, env: str, given: str, reason: str
) -> None:
    _with_a_key(bench, env)
    before = bench.crud.head_revision()
    parameters = {**SETTINGS[BAKERY], "shop_key": given}

    refused = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": parameters})

    assert refused.status_code == 422, refused.text
    assert reason in refused.json()["detail"]
    assert "hunter2" not in refused.text
    assert bench.crud.head_revision() == before


def test_a_reference_to_a_secret_is_what_the_deploy_repo_holds(bench: Bench) -> None:
    _with_a_key(bench, "${shop_key}")

    bench.install(BAKERY, parameters={**SETTINGS[BAKERY], "shop_key": "vault:kv/shop#key"})

    source = bench.crud.get("sources", "deliveries")
    env = source["versions"][source["current"]]["transform"]["env"]
    assert env == {"SHOP_API_KEY": "vault:kv/shop#key"}
    shown = {p["name"]: p for p in bench.get(BAKERY)["parameters"]}["shop_key"]
    assert (shown["secret"], shown["value"]) == (True, "vault:kv/shop#key")


# -- Requests --------------------------------------------------


@pytest.mark.parametrize("body", [None, {}], ids=["none", "empty"])
def test_a_plan_and_an_update_need_no_body(bench: Bench, body: dict | None) -> None:
    unnamed = bench.act(BAKERY, "plan", body)
    bench.install(BAKERY)
    bench.ship(BAKERY, "1.1.0")

    planned = bench.ok(bench.act(BAKERY, "plan", body))
    updated = bench.ok(bench.act(BAKERY, "update", body))

    # A first install has to say who it is for.
    assert (unnamed.status_code, unnamed.json()["code"]) == (422, "validation_error")
    assert (planned["change"], planned["to_version"]) == ("update", "1.1.0")
    assert updated["to_version"] == "1.1.0"


def test_the_api_describes_a_held_change_only_where_one_can_be_held(bench: Bench) -> None:
    paths = bench.app.openapi()["paths"]

    held = {
        change: paths[f"/api/v1/packs/{{name}}/{change}"]["post"]["responses"].get("202")
        for change in ("plan", "install", "update", "remove")
    }

    assert held.pop("plan") is None
    schemas = {r["content"]["application/json"]["schema"]["$ref"] for r in held.values() if r}
    assert (len([r for r in held.values() if r]), schemas) == (
        3,
        {"#/components/schemas/PackChangeResponse"},
    )


def test_a_refused_update_leaves_the_review_of_an_earlier_one(bench: Bench) -> None:
    bench.install(BAKERY)
    forge = bench.hold()
    held = bench.act(BAKERY, "update", {"parameters": {"min_celsius": 200}})
    branch = held.json()["review_branch"]
    asked = remote_blobs(bench.remote, PACK_FILES, branch)

    refused = bench.act(BAKERY, "update", {"orgs": ["nobody"]})

    assert (held.status_code, refused.status_code, len(forge.titles)) == (202, 422, 1)
    assert remote_blobs(bench.remote, PACK_FILES, branch) == asked
    bench.merge(branch)
    assert "200" in bench.crud.get("rules", "cold-oven")["original_sql"]


def test_an_org_admin_is_not_shown_a_source_bound_to_another_org(bench: Bench) -> None:
    external = {"org": "org_b"}
    content(DELIVERIES, match=None, external=external)(bench)
    bench.install(BAKERY, orgs=["org_a"])
    settings = bench.app.state.settings
    ada = caller_in_group(
        bench.app, settings, "ada", roles=["org_admin"], org_ids=[], scope="org:org_a"
    )

    listed = bench.client.get("/api/v1/sources", headers=dict(ada.headers))
    read = bench.client.get("/api/v1/sources/deliveries", headers=dict(ada.headers))

    names = {source["name"] for source in bench.ok(listed)["items"]}
    assert ("oven-temps" in names, "deliveries" in names) == (True, False)
    assert (read.status_code, read.json()["code"]) == (403, "org_not_granted")


def test_a_source_is_bound_to_an_org_that_exists(bench: Bench) -> None:
    content(DELIVERIES, match=None, external={"org": "nobody"})(bench)
    body = {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]}

    given = bench.act(TELCO, "install", {"orgs": ["org_a"], "parameters": {"bgp_org": "nobody"}})
    shipped = bench.act(BAKERY, "install", body)

    codes = [(answer.status_code, answer.json()["code"]) for answer in (given, shipped)]
    assert codes == [(422, "invalid_pack"), (422, "pack_content_refused")]
    assert all("nobody" in answer.json()["detail"] for answer in (given, shipped))


@pytest.mark.parametrize(
    ("dead_letters", "edited"),
    [
        pytest.param({"file_durable": True}, False, id="the-engines-own"),
        pytest.param({"file_durable": True, "file_max_bytes": 1024}, True, id="a-size-limit"),
        pytest.param({"file_durable": False}, True, id="not-synced"),
    ],
)
def test_an_apps_dead_letter_settings_are_the_operators(
    bench: Bench, dead_letters: dict[str, Any], edited: bool
) -> None:
    instance = instances.instance_of("dfe-receiver", SEED_INSTANCE)
    overlay = instances.initial_overlay(instance)
    set_path(overlay, "config.routing.dlq", dead_letters)
    bench.crud.put("helmvars", instance.overlay_name, overlay, "op")
    apps = PackApps(None, bench.app.state.settings, StagedCrud(bench.crud))  # ty: ignore[invalid-argument-type]

    assert apps.authored(instance.overlay_name) is edited
