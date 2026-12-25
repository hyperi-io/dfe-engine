#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_gitops_class_reads.py
#  Purpose:      The gitops class routes and the change log show a caller what each class's own route shows
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""``/gitops/classes/{cls}/resources``, its ``/{name}/vars`` and ``/gitops/log`` against each class's own reads."""

import pytest

from tests.support.held_callers import caller_in_group, define_role
from tests.unit.test_api.test_sources_org_scope import (  # noqa: F401
    bus_deployment,
    wired_sources,
)

_ORG = "test_org"
_OTHER = "test_org_2"

CLASSES = "/api/v1/gitops/classes"

# A scoped role holding these is held to its group's orgs.
_READS = [
    "account:read",
    "governance:read",
    "group:read",
    "hunt:read",
    "role:read",
    "rule:read",
    "source:read",
]


@pytest.fixture
def deploy(wired_sources, app):  # noqa: F811
    """A deploy repo holding a document of each class an org or a grant decides the reading of."""
    crud = app.state.gitcrud
    crud.put("hunts", "beacon", {"cron": "* * * * *", "customers": [_OTHER]}, actor="a")
    crud.put("rules", "certutil", {"rule_id": "certutil"}, actor="a")
    crud.put("accounts", "root", {"groups": ["dfe-admins"], "email": "root@example.com"}, actor="a")
    crud.put("accounts", "ours", {"org": _ORG}, actor="a")
    crud.put("accounts", "theirs", {"org": _OTHER}, actor="a")
    for name, org in (("our-group", _ORG), ("their-group", _OTHER)):
        app.state.group_store.create(name, roles=[], scope=f"org:{org}")
        crud.put("groups", name, {"scope": f"org:{org}"}, actor="a")
    crud.put("roles", "hunter", {"permissions": ["hunt:read"]}, actor="a")
    return crud


@pytest.fixture
def caller(app, api_settings):
    """Build a caller holding ``permissions`` through a role that is scoped to ``_ORG`` or not."""

    def _build(permissions=_READS, *, scoped: bool):
        define_role(app, "reader", list(permissions), scoped=scoped)
        return caller_in_group(app, api_settings, "reader1", roles=["reader"], org_ids=[_ORG])

    return _build


def _names(resp) -> set[str]:
    assert resp.status_code == 200, resp.text
    return set(resp.json()["items"])


def test_a_reader_across_orgs_lists_every_name(deploy, caller):
    reader = caller(scoped=False)

    for cls in ("accounts", "groups", "hunts", "roles", "rules", "sources"):
        assert _names(reader.get(f"{CLASSES}/{cls}/resources")) == set(deploy.list(cls)), cls


@pytest.mark.parametrize(
    ("cls", "shown"),
    [
        ("accounts", {"ours"}),
        ("groups", {"our-group"}),
        ("roles", {"hunter"}),
        ("rules", {"certutil"}),
        ("sources", {"shared-source", "acme-fetch"}),
    ],
)
def test_a_held_reader_lists_the_names_its_own_route_shows(deploy, caller, cls, shown):
    assert _names(caller(scoped=True).get(f"{CLASSES}/{cls}/resources")) == shown


@pytest.mark.parametrize("path", ["resources", "resources/beacon/vars"])
def test_a_held_reader_gets_the_hunt_routes_refusal(deploy, caller, path):
    reader = caller(scoped=True)
    own = reader.get("/api/v1/hunts/beacon")

    resp = reader.get(f"{CLASSES}/hunts/{path}")

    assert (own.status_code, resp.status_code) == (403, 403), resp.text
    assert resp.json()["detail"] == own.json()["detail"]


@pytest.mark.parametrize(
    ("cls", "name", "status"),
    [
        ("accounts", "ours", 200),
        ("accounts", "root", 404),
        ("accounts", "theirs", 404),
        ("groups", "our-group", 200),
        ("groups", "their-group", 404),
        ("roles", "hunter", 200),
        ("rules", "certutil", 200),
        ("sources", "acme-fetch", 200),
        ("sources", "default-fetch", 403),
        ("sources", "other-fetch", 403),
        ("sources", "shared-source", 200),
    ],
)
def test_a_held_reader_reads_the_vars_of_what_its_own_route_shows(
    deploy, caller, cls, name, status
):
    reader = caller(scoped=True)

    resp = reader.get(f"{CLASSES}/{cls}/resources/{name}/vars")

    assert resp.status_code == status, resp.text
    if status == 404:
        absent = reader.get(f"{CLASSES}/{cls}/resources/{name}-absent/vars")
        assert resp.json()["code"] == absent.json()["code"]
        assert resp.json()["detail"] == absent.json()["detail"].replace(f"{name}-absent", name)
    # The two accounts here are in the deploy repo alone, and roles and rules hold no org.
    if cls in ("groups", "sources"):
        route = {"groups": "auth/groups"}.get(cls, cls)
        own = reader.get(f"/api/v1/{route}/{name}")
        assert own.status_code == status, own.text
        assert own.json().get("code") == resp.json().get("code")


@pytest.mark.parametrize(
    ("cls", "name", "missing"),
    [
        ("accounts", "root", "account:read"),
        ("roles", "hunter", "role:read"),
    ],
)
def test_a_class_needs_the_grant_its_own_route_needs(deploy, caller, cls, name, missing):
    reader = caller([grant for grant in _READS if grant != missing], scoped=False)

    for path in ("resources", f"resources/{name}/vars"):
        resp = reader.get(f"{CLASSES}/{cls}/{path}")
        assert resp.status_code == 403, resp.text
        assert missing in resp.json()["detail"]


def test_a_group_lists_only_for_a_caller_that_sees_it(deploy, caller):
    reader = caller([grant for grant in _READS if grant != "group:read"], scoped=False)

    assert _names(reader.get(f"{CLASSES}/groups/resources")) == set()
    assert reader.get(f"{CLASSES}/groups/resources/their-group/vars").status_code == 404


@pytest.mark.parametrize("params", [{}, {"group_by": "scope"}], ids=["flat", "grouped"])
def test_the_change_log_opens_to_a_reader_across_orgs_alone(deploy, caller, params):
    held = caller(scoped=True).get("/api/v1/gitops/log", params=params)

    assert held.status_code == 403, held.text
    assert "governance:read" in held.json()["detail"]


def test_a_reader_across_orgs_reads_the_change_log(deploy, caller):
    resp = caller(scoped=False).get("/api/v1/gitops/log")

    assert resp.status_code == 200, resp.text
    assert resp.json()["entries"]
