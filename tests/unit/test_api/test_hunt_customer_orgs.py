#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_hunt_customer_orgs.py
#  Purpose:      A hunt's customers are org names, saved with the tenant ids they resolve to
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""POST and PUT /api/v1/hunts resolve each customer org to its tenant ids, as the runner reads them.

The console sends org names, and the runner quoted them as ``_org_id`` values, so
an org declaring tenant ids got a hunt that matched nothing. The runner cannot
read the org registry, so the engine stores what each name resolves to.
"""

import pytest
from fastapi.testclient import TestClient

from dfe_engine.api.deps import _registries
from dfe_engine.hunts.rule_model import Rule
from dfe_engine.hunts.rule_registry import RuleRegistry
from dfe_engine.hunts.schedule_publish import spec_sources
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.yaml_utils import yaml_load
from tests.support.held_callers import caller_in_group, define_role

pytestmark = pytest.mark.usefixtures("certutil_rule")

HUNTS = "/api/v1/hunts"
_HUNT = {
    "name": "windows_hunt",
    "cron": "*/5 * * * *",
    "rules": ["certutil"],
    "global_source_table_name": "dfe.main",
    "global_target_table_name": "dfe.detection",
}


@pytest.fixture
def orgs(client: TestClient, admin_headers: dict[str, str]) -> None:
    for body in (
        {"name": "acme", "org_ids": ["acme-1", "acme-2"]},
        {"name": "globex"},
        {"name": "initech", "org_ids": ["initech-1"]},
    ):
        resp = client.post("/api/v1/orgs", json=body, headers=admin_headers)
        assert resp.status_code == 201, resp.text


def _stored(api_settings) -> dict:
    return yaml_load(f"{api_settings.hunts.hunt_dir}/windows_hunt.yaml")


def test_each_customer_is_saved_with_the_tenant_ids_it_resolves_to(
    client, admin_headers, api_settings, orgs
):
    resp = client.post(
        HUNTS, json={**_HUNT, "customers": ["acme", "globex"]}, headers=admin_headers
    )

    assert resp.status_code == 201, resp.text
    resolved = {"acme": ["acme-1", "acme-2"], "globex": ["globex"]}
    assert resp.json()["customer_tenant_ids"] == resolved
    assert _stored(api_settings)["customers"] == ["acme", "globex"]
    assert _stored(api_settings)["customer_tenant_ids"] == resolved


def test_the_runner_reads_the_resolved_tenant_ids_not_the_org_names(
    client, admin_headers, api_settings, orgs
):
    rules = RuleRegistry(
        rules_directory=api_settings.hunts.rules_dir, writable=True, refresh_interval=0
    )
    try:
        rules.save(
            Rule(rule_id="certutil", name="Certutil", where_clause="process_name = 'certutil.exe'")
        )
    finally:
        rules.close()
    assert (
        client.post(HUNTS, json={**_HUNT, "customers": ["acme"]}, headers=admin_headers).status_code
        == 201
    )
    database = api_settings.clickhouse.effective_data_database

    specs = load_specs(api_settings.hunts.hunt_dir, **spec_sources(api_settings, database))

    (statement,) = specs["windows_hunt"].queries
    assert "_org_id IN ('acme-1', 'acme-2')" in statement.sql
    assert "'acme'" not in statement.sql


def test_a_customer_naming_no_registered_org_is_refused_and_nothing_is_saved(
    client, admin_headers, api_settings, orgs
):
    resp = client.post(HUNTS, json={**_HUNT, "customers": ["acme", "ghost"]}, headers=admin_headers)

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "unknown_org"
    assert "'ghost'" in resp.json()["detail"]
    assert client.get(f"{HUNTS}/windows_hunt", headers=admin_headers).status_code == 404


def test_a_tenant_id_is_not_accepted_in_place_of_an_org_name(client, admin_headers, orgs):
    resp = client.post(HUNTS, json={**_HUNT, "customers": ["acme-1"]}, headers=admin_headers)

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "unknown_org"


def test_an_update_resolves_the_customers_afresh(client, admin_headers, api_settings, orgs):
    assert (
        client.post(HUNTS, json={**_HUNT, "customers": ["acme"]}, headers=admin_headers).status_code
        == 201
    )
    body = {key: value for key, value in _HUNT.items() if key != "name"}

    resp = client.put(
        f"{HUNTS}/windows_hunt", json={**body, "customers": ["initech"]}, headers=admin_headers
    )

    assert resp.status_code == 200, resp.text
    assert _stored(api_settings)["customer_tenant_ids"] == {"initech": ["initech-1"]}


def test_tenant_ids_a_caller_sends_are_never_stored(client, admin_headers, api_settings, orgs):
    resp = client.post(
        HUNTS,
        json={**_HUNT, "customers": ["globex"], "customer_tenant_ids": {"globex": ["acme-1"]}},
        headers=admin_headers,
    )

    assert resp.status_code == 201, resp.text
    assert _stored(api_settings)["customer_tenant_ids"] == {"globex": ["globex"]}


@pytest.fixture
def acme_author(app, client, api_settings, orgs) -> TestClient:
    """A caller who may write hunts, held to acme."""
    define_role(app, "org_hunter", ["hunt:*", "rule:*"], scoped=True)
    return caller_in_group(app, api_settings, "hunter", roles=["org_hunter"], org_ids=["acme"])


@pytest.mark.parametrize(
    ("customers", "status"),
    [
        pytest.param(["acme"], 201, id="own"),
        pytest.param(["globex"], 403, id="another"),
        pytest.param(["acme", "globex"], 403, id="own-and-another"),
        pytest.param(["ghost"], 403, id="unregistered"),
    ],
)
def test_an_author_makes_a_hunt_only_over_orgs_they_may_read(
    acme_author, client, admin_headers, customers, status
):
    resp = acme_author.post(HUNTS, json={**_HUNT, "customers": customers})

    assert resp.status_code == status, resp.text
    if status == 403:
        assert resp.json()["code"] == "org_not_granted"
        assert "acme" not in resp.json()["detail"]
    stored = client.get(f"{HUNTS}/windows_hunt", headers=admin_headers)
    assert stored.status_code == (200 if status == 201 else 404)


@pytest.mark.parametrize(
    ("held", "customers", "status"),
    [
        pytest.param(["acme"], ["acme"], 200, id="own"),
        pytest.param(["acme"], ["acme", "globex"], 403, id="another-added"),
        pytest.param(["acme", "globex"], ["globex", "acme"], 403, id="shared-as-stored"),
        pytest.param(["acme", "globex"], ["acme"], 403, id="another-dropped"),
        pytest.param(["globex"], ["acme"], 403, id="another-s-taken"),
    ],
)
def test_an_edit_needs_every_org_the_hunt_reads_and_every_org_it_names(
    acme_author, client, admin_headers, api_settings, held, customers, status
):
    made = client.post(HUNTS, json={**_HUNT, "customers": held}, headers=admin_headers)
    assert made.status_code == 201, made.text
    body = {k: v for k, v in _HUNT.items() if k != "name"} | {"cron": "0 * * * *"}

    resp = acme_author.put(f"{HUNTS}/windows_hunt", json={**body, "customers": customers})

    assert resp.status_code == status, resp.text
    stored = _stored(api_settings)
    changed = status == 200
    assert stored["cron"] == ("0 * * * *" if changed else _HUNT["cron"])
    assert stored["customers"] == (customers if changed else held)


@pytest.mark.parametrize(
    ("held", "granted"),
    [pytest.param(["acme"], True, id="own"), pytest.param(["acme", "globex"], False, id="shared")],
)
@pytest.mark.parametrize("ask", ["run", "delete"])
def test_running_or_deleting_a_hunt_needs_every_org_it_reads(
    acme_author, client, admin_headers, held, granted, ask
):
    made = client.post(HUNTS, json={**_HUNT, "customers": held}, headers=admin_headers)
    assert made.status_code == 201, made.text
    hunt = f"{HUNTS}/windows_hunt"

    resp = acme_author.post(f"{hunt}/run") if ask == "run" else acme_author.delete(hunt)

    assert (resp.status_code != 403) is granted, resp.text
    if not granted:
        assert resp.json()["code"] == "org_not_granted"
        assert "globex" not in resp.json()["detail"]
    gone = ask == "delete" and granted
    assert client.get(hunt, headers=admin_headers).status_code == (404 if gone else 200)


@pytest.mark.parametrize("ask", ["run", "delete", "edit"])
def test_a_hunt_that_names_no_org_takes_a_grant_over_every_org(
    acme_author, client, admin_headers, ask
):
    registry = _registries["hunt_configs"]
    registry.save("platform_hunt", {"cron": "0 * * * *", "rules": [], "customers": []})
    hunt = f"{HUNTS}/platform_hunt"
    body = {k: v for k, v in _HUNT.items() if k != "name"} | {"customers": ["acme"]}

    resp = {
        "run": lambda: acme_author.post(f"{hunt}/run"),
        "delete": lambda: acme_author.delete(hunt),
        "edit": lambda: acme_author.put(hunt, json=body),
    }[ask]()

    assert resp.status_code == 403, resp.text
    assert resp.json()["code"] == "org_not_granted"
    assert registry.get("platform_hunt")["customers"] == []


@pytest.mark.parametrize(
    "odd",
    [
        {"customers": "acme"},
        {"customers": [1, "acme"]},
        {"global_source_table_name": None, "global_target_table_name": 7},
        {"cron": 5},
    ],
)
def test_a_hunt_with_a_badly_typed_field_is_still_listed(client, admin_headers, odd):
    registry = _registries["hunt_configs"]
    plain = {"cron": "0 * * * *", "customers": ["acme"], "rules": []}
    registry.save("windows_hunt", plain)
    registry.save("odd_hunt", plain | odd)

    resp = client.get(HUNTS, headers=admin_headers)

    assert resp.status_code == 200, resp.text
    assert {row["name"] for row in resp.json()["items"]} >= {"odd_hunt", "windows_hunt"}
