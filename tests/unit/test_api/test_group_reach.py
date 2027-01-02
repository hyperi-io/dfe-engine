#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_group_reach.py
#  Purpose:      Who may give someone a group that names orgs, sets a ClickHouse tier or grants query:direct
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Giving such a group takes system:write or a place in it, whichever route gives it."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.support.held_callers import caller_in_group, define_role

GROUPS = "/api/v1/auth/groups"
ACCOUNTS = "/api/v1/auth/accounts"
SCIM = "/api/v1/scim/v2"
PASSWORD = "Correct-Horse-Battery-9"
MANAGES = ["group:*", "account:*", "api_key:*", "role:*", "query:read", "query:direct"]

REACHES: dict[str, dict[str, Any]] = {
    "org_ids": {"org_ids": ["acme"], "roles": ["reader"]},
    "ch_tier": {"ch_tier": "analyst_tier_3", "roles": ["reader"]},
    "query:direct": {"roles": ["sql_reader"]},
}
EVERYDAY: dict[str, Any] = {"roles": ["reader"]}


def _add_member(caller: TestClient, _app: Any) -> Any:
    return caller.post(f"{GROUPS}/target/members", json={"username": "ann"})


def _put_members(caller: TestClient, app: Any) -> Any:
    kept = app.state.group_store.get("target").members
    return caller.put(f"{GROUPS}/target", json={"members": [*kept, "ann"]})


def _put_roles(caller: TestClient, app: Any) -> Any:
    roles = app.state.group_store.get("target").roles
    app.state.group_store.update("target", roles=[])
    return caller.put(f"{GROUPS}/target", json={"roles": roles})


def _put_link(caller: TestClient, _app: Any) -> Any:
    link = {"source_id": "ext-target", "source_provider": "scim"}
    return caller.put(f"{GROUPS}/target", json=link)


def _create_account(caller: TestClient, _app: Any) -> Any:
    body = {"username": "new", "password": PASSWORD, "name": "New", "groups": ["target"]}
    return caller.post(ACCOUNTS, json=body)


def _put_account_groups(caller: TestClient, _app: Any) -> Any:
    return caller.put(f"{ACCOUNTS}/ann", json={"groups": ["target"]})


def _create_api_key(caller: TestClient, _app: Any) -> Any:
    return caller.post("/api/v1/auth/api-keys", json={"name": "more", "groups": ["target"]})


def _scim_put(caller: TestClient, app: Any) -> Any:
    kept = app.state.group_store.get("target").members
    body = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
        "displayName": "target",
        "members": [{"value": name} for name in [*kept, "ann"]],
    }
    return caller.put(f"{SCIM}/Groups/target", json=body)


def _scim_patch(caller: TestClient, _app: Any) -> Any:
    body = {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
        "Operations": [{"op": "add", "path": "members", "value": [{"value": "ann"}]}],
    }
    return caller.patch(f"{SCIM}/Groups/target", json=body)


def _scim_create_user(caller: TestClient, app: Any) -> Any:
    """Provision the account of a name the group already lists."""
    app.state.group_store.add_member("target", "new")
    body = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": "new"}
    return caller.post(f"{SCIM}/Users", json=body)


type Way = Callable[[TestClient, Any], Any]

SCIM_WAYS: dict[str, Way] = {
    "scim_put": _scim_put,
    "scim_patch": _scim_patch,
    "scim_create_user": _scim_create_user,
}
WAYS: dict[str, Way] = {
    "add_member": _add_member,
    "put_members": _put_members,
    "put_roles": _put_roles,
    "put_link": _put_link,
    "create_account": _create_account,
    "put_account_groups": _put_account_groups,
    "create_api_key": _create_api_key,
    **SCIM_WAYS,
}


@pytest.fixture
def managed(client, app, admin_headers):
    """The app with org acme, a role granting ``query:direct``, an everyday one and ann's account."""
    created = client.post("/api/v1/orgs", headers=admin_headers, json={"name": "acme"})
    assert created.status_code == 201, created.text
    define_role(app, "reader", ["query:read"], scoped=False)
    define_role(app, "sql_reader", ["query:read", "query:direct"], scoped=False)
    define_role(app, "manager", MANAGES, scoped=False)
    define_role(app, "platform_manager", [*MANAGES, "system:write"], scoped=False)
    app.state.account_store.create("ann", PASSWORD, groups=[])
    return app


def _target(app: Any, fields: dict[str, Any]) -> None:
    app.state.group_store.create("target", roles=fields["roles"])
    app.state.group_store.update("target", **fields)


def _manager(app: Any, settings: Any, role: str = "manager") -> TestClient:
    return caller_in_group(app, settings, "lead", roles=[role], org_ids=[])


def _holders(app: Any) -> tuple[Any, ...]:
    """Everything that says who holds the group, bar the name one way lists before its request."""
    group = app.state.group_store.get("target")
    members = [name for name in group.members if name != "new"]
    accounts = {a.username: sorted(a.groups) for a in app.state.account_store.list()}
    return members, group.source_id, accounts, len(app.state.api_key_store.list())


@pytest.mark.parametrize("reach", REACHES)
@pytest.mark.parametrize("way", WAYS)
class TestGivingAGroupWithReach:
    def test_a_manager_outside_it_is_refused(self, managed, api_settings, way, reach):
        _target(managed, REACHES[reach])
        caller = _manager(managed, api_settings)
        before = _holders(managed)

        answer = WAYS[way](caller, managed)

        assert answer.status_code == 403, answer.text
        assert "needs system:write system-wide or membership" in answer.text
        assert _holders(managed) == before

    @pytest.mark.parametrize("held", ["system:write", "membership"])
    def test_system_write_or_membership_is_enough(self, managed, api_settings, way, reach, held):
        _target(managed, REACHES[reach])
        role = "platform_manager" if held == "system:write" else "manager"
        caller = _manager(managed, api_settings, role)
        if held == "membership":
            managed.state.group_store.add_member("target", "lead")

        answer = WAYS[way](caller, managed)

        assert answer.is_success, answer.text


@pytest.mark.parametrize("way", WAYS)
def test_a_manager_gives_an_everyday_group(managed, api_settings, way):
    _target(managed, EVERYDAY)
    answer = WAYS[way](_manager(managed, api_settings), managed)
    assert answer.is_success, answer.text


@pytest.mark.parametrize("reach", REACHES)
@pytest.mark.parametrize("way", SCIM_WAYS)
def test_a_connectors_api_key_gives_any_group(managed, way, reach):
    _target(managed, REACHES[reach])
    managed.state.group_store.create("connectors", roles=["manager"])
    _, key = managed.state.api_key_store.create("okta", groups=["connectors"])
    connector = TestClient(managed, raise_server_exceptions=False, headers={"X-API-Key": key})

    answer = WAYS[way](connector, managed)

    assert answer.is_success, answer.text


@pytest.mark.parametrize(
    ("role", "gives", "want"),
    [
        ("manager", {"members": ["ann"]}, 403),
        ("manager", {"source_id": "ext-new", "source_provider": "scim"}, 403),
        ("manager", {}, 201),
        ("platform_manager", {"members": ["ann"]}, 201),
    ],
    ids=["members", "link", "nobody", "system_write"],
)
def test_creating_a_group_that_grants_query_direct(managed, api_settings, role, gives, want):
    body = {"name": "fresh", "roles": ["sql_reader"], **gives}
    answer = _manager(managed, api_settings, role).post(GROUPS, json=body)
    assert answer.status_code == want, answer.text
    assert (managed.state.group_store.get("fresh") is not None) == (want == 201)


@pytest.mark.parametrize(
    ("role", "joins", "holds", "want"),
    [
        ("manager", False, True, 403),
        ("manager", True, True, 200),
        ("manager", False, False, 200),
        ("platform_manager", False, True, 200),
    ],
    ids=["outside-it", "a-member", "no-group-holds-it", "system_write"],
)
def test_adding_query_direct_to_a_groups_role(managed, api_settings, role, joins, holds, want):
    reads = ["query:read"]
    managed.state.role_store.create("analyst", description="", permissions=reads, scoped=False)
    define_role(managed, "analyst", reads, scoped=False)
    _target(managed, {"org_ids": ["acme"], "roles": ["analyst"] if holds else []})
    caller = _manager(managed, api_settings, role)
    if joins:
        managed.state.group_store.add_member("target", "lead")

    body = {"permissions": [*reads, "query:direct"]}
    answer = caller.put("/api/v1/auth/roles/analyst", json=body)

    assert answer.status_code == want, answer.text
    granted = "query:direct" in managed.state.role_store.get("analyst").permissions
    assert granted == (want == 200)
