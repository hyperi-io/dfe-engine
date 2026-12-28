#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_hunts_edit_overrides.py
#  Purpose:      An API edit of a hunt keeps the per-rule overrides its stored YAML holds
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A hunt written straight to the deploy repo can give a rule its own source and target.

The API takes rules by name only, so an edit through it keeps the stored entry of each
rule that stays in the hunt. A rule the edit drops goes with its entry, and a rule it
adds is stored by name.
"""

from pathlib import Path

import pytest
from common.hunt_files import store_rule_file

from dfe_engine.api.deps import get_hunt_config_registry, get_rule_registry
from dfe_engine.hunts.rule_compiler import rule_tables
from dfe_engine.hunts.rule_model import Rule

HUNTS = "/api/v1/hunts"
_HUNT = {
    "cron": "*/5 * * * *",
    "customers": ["org_a"],
    "global_source_table_name": "dfe.main",
    "global_target_table_name": "dfe.detection",
}
_KEPT = {
    "rule_name": "certutil",
    "source_table_name": "dfe.winaudit",
    "target_table_name": "dfe.windows_detections",
}
_DROPPED = {"rule_name": "netcat", "source_table_name": "dfe.linux"}


@pytest.fixture
def hunt_with_overrides(client, admin_headers, api_settings, customer_orgs) -> None:
    """A hunt whose stored YAML gives two rules their own source and target."""
    rules_dir = Path(api_settings.hunts.rules_dir)
    for name in ("certutil", "netcat", "added"):
        store_rule_file(rules_dir, name)
    created = client.post(
        HUNTS,
        json={"name": "windows_hunt", **_HUNT, "rules": ["certutil", "netcat"]},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    registry = get_hunt_config_registry()
    stored = registry.get("windows_hunt")
    registry.save("windows_hunt", {**stored, "rules": [dict(_KEPT), dict(_DROPPED)]})


@pytest.mark.usefixtures("hunt_with_overrides")
@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        pytest.param(
            ["certutil", "netcat"], [_KEPT, _DROPPED], id="every rule stays, every entry stays"
        ),
        pytest.param(["certutil"], [_KEPT], id="a dropped rule goes with its entry"),
        pytest.param(
            ["certutil", "added"],
            [_KEPT, {"rule_name": "added"}],
            id="an added rule is stored by name",
        ),
    ],
)
def test_an_edit_keeps_the_entry_of_each_rule_that_stays(client, admin_headers, rules, expected):
    resp = client.put(
        f"{HUNTS}/windows_hunt",
        json={**_HUNT, "cron": "*/10 * * * *", "rules": rules},
        headers=admin_headers,
    )

    assert resp.status_code == 200, resp.text
    stored = get_hunt_config_registry().get("windows_hunt")
    assert stored["cron"] == "*/10 * * * *"
    assert stored["rules"] == expected


@pytest.mark.usefixtures("hunt_with_overrides")
@pytest.mark.parametrize(
    ("tables", "status"),
    [
        pytest.param(
            ["windows_detections"],
            200,
            id="the kept target exists",
        ),
        pytest.param([], 422, id="the kept target is missing"),
    ],
)
def test_the_save_checks_the_kept_override_target(
    client, admin_headers, results_tables, tables, status
):
    for table in tables:
        results_tables.hold(table)

    resp = client.put(
        f"{HUNTS}/windows_hunt",
        json={**_HUNT, "cron": "*/10 * * * *", "rules": ["certutil"]},
        headers=admin_headers,
    )

    assert resp.status_code == status, resp.text
    if status == 422:
        assert resp.json()["code"] == "invalid_target"
        assert "dfe.windows_detections" in resp.json()["detail"]


@pytest.mark.usefixtures("hunt_with_overrides")
@pytest.mark.parametrize("ask", ["edit", "delete"])
def test_a_hunt_that_changes_during_a_write_is_a_conflict_and_keeps_the_change(
    client, admin_headers, monkeypatch, ask
):
    registry = get_hunt_config_registry()
    read = registry.read

    def read_then_changed(name: str):
        found = read(name)
        registry.save(name, {**found[1], "log_buffer": 77})
        return found

    monkeypatch.setattr(registry, "read", read_then_changed)
    path = f"{HUNTS}/windows_hunt"

    if ask == "edit":
        resp = client.put(path, json={**_HUNT, "rules": ["certutil"]}, headers=admin_headers)
    else:
        resp = client.delete(path, headers=admin_headers)

    assert (resp.status_code, resp.json()["code"]) == (409, "conflict"), resp.text
    stored = registry.get("windows_hunt")
    assert (stored["log_buffer"], stored["rules"]) == (77, [_KEPT, _DROPPED])


@pytest.mark.usefixtures("hunt_with_overrides")
@pytest.mark.parametrize("edit", [{"cron": []}, {"customers": []}, {"rules": []}])
def test_an_edit_leaves_no_schedule_customer_or_rule_empty(client, admin_headers, edit):
    resp = client.put(
        f"{HUNTS}/windows_hunt",
        json={**_HUNT, "rules": ["certutil"], **edit},
        headers=admin_headers,
    )

    assert (resp.status_code, resp.json()["code"]) == (422, "validation_error"), resp.text


@pytest.mark.usefixtures("hunt_with_overrides")
@pytest.mark.parametrize("cron", [[], "nonsense", {"a": 1}, [None], [None, "5m"]])
def test_a_stored_schedule_that_cannot_be_read_leaves_the_list_standing(
    client, admin_headers, cron
):
    registry = get_hunt_config_registry()
    registry.save("windows_hunt", {**registry.get("windows_hunt"), "cron": cron})

    resp = client.get(HUNTS, headers=admin_headers)

    assert resp.status_code == 200, resp.text
    [row] = resp.json()["items"]
    assert (row["name"], row["next_due"]) == ("windows_hunt", None)


def _entry(detail: dict, rule: str) -> dict:
    (entry,) = [entry for entry in detail["rules"] if entry["rule_name"] == rule]
    return entry


@pytest.mark.usefixtures("hunt_with_overrides")
class TestTheSourceOverrideIsOneValue:
    """The stored ``source_table_name`` is what GET shows as ``source`` and what the runner reads."""

    def test_get_shows_the_stored_source(self, client, admin_headers):
        detail = client.get(f"{HUNTS}/windows_hunt", headers=admin_headers).json()

        assert _entry(detail, "certutil")["source"] == "dfe.winaudit"
        assert _entry(detail, "certutil")["target_table_name"] == "dfe.windows_detections"

    def test_an_edit_that_leaves_it_alone_shows_it_after(self, client, admin_headers):
        resp = client.put(
            f"{HUNTS}/windows_hunt",
            json={**_HUNT, "cron": "*/10 * * * *", "rules": ["certutil"]},
            headers=admin_headers,
        )

        assert _entry(resp.json(), "certutil")["source"] == "dfe.winaudit"
        stored = get_hunt_config_registry().get("windows_hunt")
        assert stored["rules"][0]["source_table_name"] == "dfe.winaudit"

    def test_the_runner_reads_the_value_get_shows(self, client, admin_headers):
        detail = client.get(f"{HUNTS}/windows_hunt", headers=admin_headers).json()
        stored = get_hunt_config_registry().get("windows_hunt")

        tables = rule_tables(
            stored["rules"][0],
            "",
            "",
            hunt_source=stored["global_source_table_name"],
            hunt_target=stored["global_target_table_name"],
            default_target="dfe.detection",
            default_database="dfe",
        )

        shown = _entry(detail, "certutil")["source"]
        assert f"{tables.source_db}.{tables.source_table}" == shown


_LISTS = {"a": ["org_a"]}
_LISTED = {
    "rule_name": "certutil",
    "orgs": "a",
    "held": {"org_a": {"matches": 4210}},
    "over": {"org_a": 3},
}


def _give_lists(*entries: dict) -> None:
    """Store the hunt with org lists and these entries, as its generator writes it."""
    registry = get_hunt_config_registry()
    stored = registry.get("windows_hunt")
    registry.save("windows_hunt", {**stored, "org_lists": _LISTS, "rules": list(entries)})


@pytest.mark.usefixtures("hunt_with_overrides")
def test_an_edit_keeps_the_orgs_each_rule_is_for_and_get_shows_them(client, admin_headers):
    _give_lists(dict(_LISTED))

    edited = client.put(
        f"{HUNTS}/windows_hunt",
        json={**_HUNT, "cron": "*/10 * * * *", "rules": ["certutil"]},
        headers=admin_headers,
    )

    assert edited.status_code == 200, edited.text
    after = get_hunt_config_registry().get("windows_hunt")
    assert (after["cron"], after["org_lists"], after["rules"]) == (
        "*/10 * * * *",
        _LISTS,
        [_LISTED],
    )
    shown = client.get(f"{HUNTS}/windows_hunt", headers=admin_headers).json()
    assert shown["org_lists"] == _LISTS
    assert {key: _entry(shown, "certutil")[key] for key in _LISTED} == _LISTED
    saved = _entry(edited.json(), "certutil")
    assert (edited.json()["org_lists"], saved["orgs"], saved["held"], saved["over"]) == (
        {},
        None,
        {},
        {},
    )


@pytest.mark.usefixtures("hunt_with_overrides")
@pytest.mark.parametrize(
    ("edit", "says"),
    [
        ({"customers": ["org_a", "org_b"]}, "customers can't be changed"),
        ({"rules": ["certutil", "added"]}, "names no org list"),
    ],
)
def test_an_edit_the_org_lists_say_nothing_of_is_refused(client, admin_headers, edit, says):
    _give_lists(dict(_LISTED))

    resp = client.put(
        f"{HUNTS}/windows_hunt",
        json={**_HUNT, "rules": ["certutil"]} | edit,
        headers=admin_headers,
    )

    assert resp.status_code == 422, resp.text
    assert says in resp.json()["detail"]


@pytest.mark.usefixtures("hunt_with_overrides")
@pytest.mark.parametrize(
    ("entry", "fault"),
    [
        ({}, "names no org list"),
        ({"orgs": "gone"}, "names the org list 'gone'"),
        ({"orgs": ["org_a"]}, "names the org list ['org_a']"),
        ({"orgs": "a", "held": ["org_a"]}, "'held' that isn't a mapping"),
        ({"orgs": "a", "held": None, "over": None}, ""),
        ({"orgs": "a", "over": {"org_a": "many"}}, ""),
    ],
)
def test_a_hunt_with_a_broken_entry_is_shown_with_the_fault_and_can_be_stopped(
    client, admin_headers, entry, fault
):
    _give_lists(dict(_LISTED), {"rule_name": "netcat"} | entry)

    shown = client.get(f"{HUNTS}/windows_hunt", headers=admin_headers)
    stopped = client.put(
        f"{HUNTS}/windows_hunt",
        json={**_HUNT, "rules": ["certutil", "netcat"], "enabled": False},
        headers=admin_headers,
    )

    assert shown.status_code == 200, shown.text
    said = _entry(shown.json(), "netcat")["fault"]
    assert fault in said if fault else not said
    assert (stopped.status_code, stopped.json().get("enabled")) == (200, False), stopped.text


@pytest.mark.usefixtures("hunt_with_overrides")
def test_a_rule_named_twice_keeps_each_of_its_entries(client, admin_headers):
    other = {"rule_name": "certutil", "source_table_name": "dfe.other"}
    registry = get_hunt_config_registry()
    registry.save(
        "windows_hunt", {**registry.get("windows_hunt"), "rules": [dict(_KEPT), dict(other)]}
    )

    resp = client.put(
        f"{HUNTS}/windows_hunt",
        json={**_HUNT, "rules": ["certutil", "certutil"]},
        headers=admin_headers,
    )

    assert resp.status_code == 200, resp.text
    assert registry.get("windows_hunt")["rules"] == [_KEPT, other]


@pytest.mark.parametrize("route", ["rules", "rules-v2"])
@pytest.mark.parametrize("where", ["severity = 'high'", "severity = 'low'"])
def test_an_edit_of_a_generated_rule_keeps_where_it_came_from(client, admin_headers, route, where):
    rules = get_rule_registry()
    generated = Rule(
        rule_id="sigma_r",
        name="[sigma] R",
        source="main",
        source_table="main",
        where_clause="severity = 'high'",
        bound_condition={"form": 1},
        origin={"author": "A. Writer", "tags": ["attack.t1"]},
    )
    rules.save(generated)

    resp = client.put(
        f"/api/v1/{route}/sigma_r",
        json={"severity": "low", "where_clause": where},
        headers=admin_headers,
    )

    assert resp.status_code == 200, resp.text
    after = rules.get("sigma_r")
    assert (after.severity, after.where_clause) == ("low", where)
    for kept in ("origin", "created_at"):
        assert getattr(after, kept) == getattr(generated, kept)
    unedited = where == generated.where_clause
    assert after.bound_condition == (generated.bound_condition if unedited else None)
