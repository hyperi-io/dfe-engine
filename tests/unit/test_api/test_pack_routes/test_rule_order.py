#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_pack_routes/test_rule_order.py
#  Purpose:      Where a pack's sources run among the receiver's rules
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A pack's sources go first in the receiver's rule order, and leave nothing in it behind."""

import shutil
from pathlib import Path
from typing import Any

import pytest

from dfe_engine.api.v1.packs import shipped_packs_directory
from dfe_engine.ingest.store import ORDER_SETTING, SETTINGS_CLASS
from dfe_engine.packs.manifest import load_pack, pack_names
from dfe_engine.packs.routing import takes
from dfe_engine.source.catalogue import source_catalogue
from dfe_engine.source.models import SourceMatch
from dfe_engine.yaml_utils import yaml_load
from tests.unit.test_api.test_pack_routes.conftest import (
    BAKERY,
    FIXTURES,
    SETTINGS,
    TELCO,
    Bench,
    actions,
    edit,
    manifest,
)

pytestmark = [pytest.mark.unit, pytest.mark.requires_schemas]

ORDER_FILE = "governance/settings/ingest-order.yaml"
OVENS = ["source.deliveries", "source.oven-temps"]


def _order(bench: Bench) -> list[str] | None:
    """The stored order of the ``_source`` rules, None where none is stored."""
    if not bench.files(ORDER_FILE):
        return None
    bench.crud.repo.follow_remote()
    return bench.crud.get(SETTINGS_CLASS, ORDER_SETTING)["_source"]


def _store_order(bench: Bench, *blocks: str) -> None:
    doc = {"_source": list(blocks), "_org_id": ["profile.x"]}
    bench.crud.put(SETTINGS_CLASS, ORDER_SETTING, doc, "ops")


def _operators_source(bench: Bench, name: str, value: str, *, deployed: bool) -> None:
    """Store an operator's source for one dataset."""
    body = {
        **yaml_load(FIXTURES / BAKERY / "sources" / "deliveries.yaml"),
        "source": name,
        "match": {"field": "event.dataset", "operator": "equals", "value": value},
    }
    made = bench.client.post("/api/v1/sources", json=body, headers=bench.headers)
    assert made.status_code == 201, made.text
    if deployed:
        doc = bench.crud.get("sources", name)
        bench.crud.put("sources", name, {**doc, "deployed_version": doc["current"]}, "ops")


def test_an_install_goes_first_and_a_remove_takes_its_own_names_out(bench: Bench) -> None:
    _store_order(bench, "source.generic", "elastic-agent")

    bench.install(BAKERY)
    bench.install(TELCO)

    telco = ["source.bgp-updates", "source.core-probes", "source.ran-kpis"]
    assert _order(bench) == [*telco, *OVENS, "source.generic", "elastic-agent"]

    bench.ok(bench.act(BAKERY, "remove"))
    assert _order(bench) == [*telco, "source.generic", "elastic-agent"]

    bench.ok(bench.act(TELCO, "remove"))
    assert _order(bench) == ["source.generic", "elastic-agent"]
    assert bench.crud.get(SETTINGS_CLASS, ORDER_SETTING)["_org_id"] == ["profile.x"]


def test_the_order_is_in_the_packs_commit_and_goes_with_its_last_name(bench: Bench) -> None:
    before = len(bench.commits())
    bench.install(BAKERY)
    assert (_order(bench), len(bench.commits())) == (OVENS, before + 1)

    bench.ok(bench.act(BAKERY, "remove"))
    assert (_order(bench), len(bench.commits())) == (None, before + 2)


def test_an_update_leaves_the_order_an_operator_gave_its_sources(bench: Bench) -> None:
    bench.install(BAKERY)
    _store_order(bench, "source.oven-temps", "source.generic", "source.deliveries")

    bench.ship(BAKERY, "1.1.0")
    bench.ok(bench.act(BAKERY, "update"))
    assert _order(bench) == ["source.oven-temps", "source.generic", "source.deliveries"]

    def drop_a_source(folder: Path) -> None:
        # Another file takes its place, since the console items that read it go too.
        (folder / "sources" / "deliveries.yaml").replace(folder / "sources" / "drops.yaml")
        edit(folder / "sources" / "drops.yaml", source="drops")
        for shown in (folder / "console").rglob("*.*"):
            shown.write_text(
                shown.read_text(encoding="utf-8").replace("deliveries", "drops"), encoding="utf-8"
            )

    bench.ship(BAKERY, "1.2.0", drop_a_source)
    updated = actions(bench.ok(bench.act(BAKERY, "update")))
    assert (updated["sources/deliveries"], updated["sources/drops"]) == ("delete", "create")
    assert _order(bench) == ["source.drops", "source.oven-temps", "source.generic"]


def test_the_xdr_update_from_1_1_0_puts_compliance_ahead_of_a_windows_source(
    bench: Bench,
) -> None:
    """A source that takes every Windows channel would otherwise take compliance's."""
    shipped = shipped_packs_directory() / "xdr"
    folder = bench.packs / "xdr"
    shipped.copy(folder)
    for added in [*folder.rglob("*compliance*")]:
        added.unlink()
    shown = yaml_load(folder / "pack.yaml")
    needs, covers = shown["needs"], shown["covers"]
    needs["apps"] = [app for app in needs["apps"] if app["source"] != "compliance"]
    covers.pop("compliance")
    edit(folder / "pack.yaml", version="1.1.0", needs=needs, covers=covers)
    bench.install("xdr")
    older = ["source.windows-forwarded", "source.linux", "source.macos", "source.windows"]
    _store_order(bench, *older)

    shutil.rmtree(folder)
    shipped.copy(folder)
    updated = actions(bench.ok(bench.act("xdr", "update")))

    assert updated["sources/compliance"] == "create"
    assert _order(bench) == ["source.compliance", *older]


def test_an_order_that_cannot_be_read_is_left_by_a_remove(bench: Bench) -> None:
    bench.install(BAKERY)
    damaged = {"_source": "all of them"}
    bench.crud.put(SETTINGS_CLASS, ORDER_SETTING, damaged, "ops")

    removed = bench.ok(bench.act(BAKERY, "remove"))

    assert removed["warnings"] == ["The receiver's rule order can't be read, so it stays as it is"]
    assert bench.crud.get(SETTINGS_CLASS, ORDER_SETTING) == damaged


def test_a_held_install_changes_an_order_already_there(bench: Bench) -> None:
    _store_order(bench, "source.generic")
    forge = bench.hold()

    held = bench.act(BAKERY, "install", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})

    assert (held.status_code, len(forge.titles)) == (202, 1), held.text
    assert _order(bench) == ["source.generic"]
    bench.merge(held.json()["review_branch"])
    assert _order(bench) == [*OVENS, "source.generic"]


def test_an_overlap_with_a_deployed_source_is_named_and_refuses_nothing(bench: Bench) -> None:
    _operators_source(bench, "beats-audit", "auditd.log", deployed=True)
    _operators_source(bench, "beats-draft", "auditd.other", deployed=False)
    _operators_source(bench, "beats-mail", "postfix.log", deployed=True)
    manifest(covers={"deliveries": ["auditd.*"], "oven-temps": ["system.auth"]})(bench)

    planned = bench.ok(
        bench.act(BAKERY, "plan", {"orgs": ["org_a"], "parameters": SETTINGS[BAKERY]})
    )
    installed = bench.install(BAKERY)

    for answer in (planned, installed):
        assert [line for line in answer["warnings"] if "rule order" in line] == [
            "sources/deliveries and sources/beats-audit both match auditd.*: the one first in "
            "the rule order takes the records"
        ]


@pytest.mark.parametrize(
    ("match", "dataset", "taken"),
    [
        ({"field": "f", "value": "auditd.log"}, "auditd.log", True),
        ({"field": "f", "value": "auditd.log"}, "auditd.*", True),
        ({"field": "f", "value": "auditd.log"}, "auditd_manager.auditd", False),
        ({"field": "f", "operator": "starts_with", "value": "windows."}, "windows.forwarded", True),
        ({"field": "f", "operator": "starts_with", "value": "windows.p"}, "windows.*", True),
        ({"field": "f", "operator": "starts_with", "value": "windows.p"}, "windows.sysmon", False),
        ({"field": "f", "operator": "ends_with", "value": ".log"}, "auditd.log", True),
        ({"field": "f", "operator": "includes", "value": "audit"}, "auditd.log", True),
        ({"field": "f", "operator": "not_equals", "value": "a.b"}, "auditd.log", False),
        ({"field": "event.dataset", "operator": "exists"}, "auditd.log", True),
        ({"field": "host.name", "operator": "exists"}, "auditd.log", False),
        ({"field": "f", "value": "auditd.log", "negate": True}, "auditd.log", False),
        ({"any": [{"field": "f", "value": "a.b"}, {"field": "g", "value": "c.d"}]}, "c.d", True),
    ],
)
def test_which_match_takes_a_dataset(match: dict[str, Any], dataset: str, taken: bool) -> None:
    assert takes(SourceMatch.model_validate(match), dataset) is taken


# What hyperi-agent calls logs the catalogue has under another name.
_AGENT_DATASETS = (
    "hyperi.compliance",
    "linux.auditd",
    "linux.sysmon",
    "windows.hyperi_compliance",
)


@pytest.mark.parametrize(
    ("name", "dataset"),
    [
        ("compliance", "hyperi.compliance"),
        ("compliance", "windows.hyperi_compliance"),
        ("linux", "linux.auditd"),
        ("linux", "linux.sysmon"),
    ],
)
def test_the_xdr_plan_names_an_overlap_on_an_agents_dataset(
    bench: Bench, name: str, dataset: str
) -> None:
    (shipped_packs_directory() / "xdr").copy(bench.packs / "xdr")

    def named() -> list[str]:
        planned = bench.ok(bench.act("xdr", "plan", {"orgs": ["org_a"]}))
        return [line for line in planned["warnings"] if "both match" in line]

    assert named() == []
    _operators_source(bench, "mine", dataset, deployed=True)

    line = f"sources/{name} and sources/mine both match {dataset}: the one first"
    assert any(warning.startswith(line) for warning in named())


def _unknown_datasets(folder: Path) -> list[str]:
    """Each dataset a pack says it covers that dfe-schemas' catalogue has none of."""
    known = [
        SourceMatch(field="event.dataset", operator="equals", value=entry.dataset)
        for entry in source_catalogue().entries.values()
    ] + [SourceMatch(field="event.dataset", value=dataset) for dataset in _AGENT_DATASETS]
    return [
        dataset
        for datasets in load_pack(folder).manifest.covers.values()
        for dataset in datasets
        if not any(takes(match, dataset) for match in known)
    ]


def test_every_shipped_pack_covers_datasets_the_catalogue_knows(tmp_path: Path) -> None:
    shipped = shipped_packs_directory()
    unknown = {name: _unknown_datasets(shipped / name) for name in pack_names(shipped)}
    assert not any(unknown.values()), unknown

    # The check finds a typo, exact or with a wildcard.
    folder = tmp_path / BAKERY
    (FIXTURES / BAKERY).copy(folder)
    edit(folder / "pack.yaml", covers={"deliveries": ["auditd.log", "audtd.log", "widnows.*"]})
    assert _unknown_datasets(folder) == ["audtd.log", "widnows.*"]
