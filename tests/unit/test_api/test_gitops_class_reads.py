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


_ACTIONS = "/api/v1/governance"
_AUTHOR = ["governance:write", "helmvars:write", "hunt:write", "rule:write", "source:write"]

# One change to a document of each class, with the value stored there.
_CHANGES = {
    ("hunts", "beacon", "cron"): ("5 * * * *", "* * * * *"),
    ("rules", "certutil", "description"): ("new text", "stored text"),
    ("rules", "counted", "next.counts.test_org_2"): (7, 5),
    ("infravars", "kafka", "kafka.replicas"): (7, 5),
    ("sources", "other-fetch", "description"): ("new text", "other text"),
}


@pytest.fixture
def dialled(deploy):
    """The deploy repo with a stored value behind each change of ``_CHANGES``."""
    rule = {"rule_id": "certutil", "name": "certutil", "where_clause": "a = 1"}
    deploy.put("rules", "certutil", rule | {"description": "stored text"}, actor="a")
    counted = {"rule_id": "counted", "name": "counted", "next": {"counts": {_OTHER: 5}}}
    deploy.put("rules", "counted", rule | counted, actor="a")
    aliased = {"rule_id": "aliased", "where_clause": "a = 1 AS stored_alias"}
    deploy.put("rules", "aliased", rule | aliased, actor="a")
    hunt = deploy.get("hunts", "beacon")
    hunt |= {"log_buffer": 60, "rules": [{"rule_name": "certutil"}]}
    hunt |= {"global_source_table_name": "dfe.main", "global_target_table_name": "dfe.detection"}
    deploy.put("hunts", "beacon", hunt, actor="a")
    deploy.put("infravars", "kafka", {"kafka": {"replicas": 5}}, actor="a")
    kafka = {"brokers": "stored:9092", "sasl": {"password": "stored-pw"}}
    receiver = {"keda": {"enabled": True}, "config": {"kafka": kafka}}
    deploy.put("helmvars", "receiver-default", receiver, actor="a")
    source = deploy.get("sources", "other-fetch")
    deploy.put("sources", "other-fetch", source | {"description": "other text"}, actor="a")
    return deploy


def _dial(changes) -> dict:
    return {
        "name": "dial",
        "description": "dial",
        "required_action": "action:invoke:dial",
        "changes": [
            {"cls": cls, "name": name, "path": path, "value": value}
            for (cls, name, path), value in changes.items()
        ],
    }


@pytest.mark.parametrize("route", ["validate", "invoke"])
@pytest.mark.parametrize(
    ("grants", "scoped", "shown"),
    [
        pytest.param([], False, set(), id="no-reads"),
        pytest.param(["rule:read"], False, {"certutil", "counted"}, id="one-class"),
        pytest.param(
            [*_READS, "helmvars:read"], True, {"certutil", "kafka"}, id="held-to-another-org"
        ),
        pytest.param(
            [*_READS, "helmvars:read"],
            False,
            {"beacon", "certutil", "counted", "kafka", "other-fetch"},
            id="across-orgs",
        ),
    ],
)
def test_an_action_diff_shows_what_the_caller_may_read(
    dialled, caller, route, grants, scoped, shown
):
    action = _dial({key: new for key, (new, _) in _CHANGES.items()})
    dialled.put("actions", "dial", action, actor="a")
    author = caller([*_AUTHOR, "action:invoke:dial", *grants], scoped=scoped)

    if route == "validate":
        resp = author.post(f"{_ACTIONS}/admin/actions/validate", json=action)
    else:
        resp = author.post(f"{_ACTIONS}/actions/dial/invoke", params={"dry_run": True})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert {(d["cls"], d["name"], d["path"]): (d["new"], d["old"]) for d in body["diff"]} == {
        key: values for key, values in _CHANGES.items() if key[1] in shown
    }
    assert body["not_shown"] == [f"{cls}/{name}" for cls, name, _ in _CHANGES if name not in shown]


@pytest.mark.parametrize(
    ("scoped", "figures"), [(True, set()), (False, {"next.counts.test_org_2"})]
)
def test_a_rules_waiting_figures_open_to_a_reader_across_orgs(dialled, caller, scoped, figures):
    resp = caller(scoped=scoped).get(f"{CLASSES}/rules/resources/counted/vars")

    paths = {row["path"] for row in resp.json()["items"]}
    assert paths == {"rule_id", "name", "where_clause", *figures}


# Changes refused for what is stored, each with text only its document holds.
_REFUSED = {
    "scale_down_refused": ({("infravars", "kafka", "kafka.replicas"): 3}, "5 -> 3"),
    "invalid_document": ({("rules", "aliased", "description"): "new text"}, "stored_alias"),
    "policy_violation": ({("helmvars", "receiver-default", "replicaCount"): 3}, "KEDA"),
    "credential_reentry_required": (
        {("helmvars", "receiver-default", "config.kafka.brokers"): "new:9092"},
        "credential",
    ),
    "action_forbidden": (
        {("helmvars", "dfe-fetcher-acme-values", "keda.maxReplicas"): 3},
        "does not exist",
    ),
    "invalid_target": ({("hunts", "beacon", "enabled"): True}, "dfe.gone"),
}
_HIDDEN_CODES = dict.fromkeys(
    (
        "credential_reentry_required",
        "invalid_target",
        "policy_violation",
        "scale_down_refused",
    ),
    "action_forbidden",
)
"""The refusals whose own code would give the reason, and the code a caller kept from it reads."""


@pytest.mark.parametrize("route", ["validate", "invoke"])
@pytest.mark.parametrize("code", list(_REFUSED))
@pytest.mark.parametrize("reads", [True, False], ids=["reader", "no-reads"])
def test_an_action_refusal_quotes_only_what_the_caller_may_read(
    dialled, caller, results_tables, route, code, reads
):
    paused = {"enabled": False, "global_target_table_name": "dfe.gone"}
    dialled.put("hunts", "beacon", dialled.get("hunts", "beacon") | paused, actor="a")
    changes, quoted = _REFUSED[code]
    ((cls, name, path),) = changes
    action = _dial(changes)
    dialled.put("actions", "dial", action, actor="a")
    grants = ["helmvars:read", "hunt:read", "rule:read"] if reads else []
    author = caller([*_AUTHOR, "action:invoke:dial", *grants], scoped=False)

    if route == "validate":
        resp = author.post(f"{_ACTIONS}/admin/actions/validate", json=action)
        assert resp.json()["valid"] is False
        (told,) = resp.json()["errors"]
    else:
        resp = author.post(f"{_ACTIONS}/actions/dial/invoke")
        assert resp.json()["code"] == (code if reads else _HIDDEN_CODES.get(code, code))
        if resp.json()["code"] == "action_forbidden":
            assert resp.status_code == 403
        told = resp.json()["detail"]

    assert (quoted in told) is reads, told
    if not reads:
        whole = code in ("invalid_document", "policy_violation")
        whole |= (code, route) == ("invalid_target", "invoke")
        where = f"{cls}/{name}" + ("" if whole else f":{path}")
        assert told == f"{where}: refused, and the reason is not shown because you may not read it"


def test_a_validate_without_the_write_grant_tells_nothing_of_the_document(dialled, caller):
    author = caller(["governance:write"], scoped=False)
    answers = []
    for replicas in (3, 7):
        action = _dial({("infravars", "kafka", "kafka.replicas"): replicas})
        answers.append(author.post(f"{_ACTIONS}/admin/actions/validate", json=action).json())

    assert answers[0] == answers[1]
    assert answers[0]["valid"] is False


@pytest.mark.parametrize(
    ("cls", "status", "code"),
    [("catalogue", 200, None), ("hunts", 400, "invalid_name")],
)
def test_a_nested_name_is_read_where_its_class_nests(
    deploy, client, admin_headers, cls, status, code
):
    deploy.put("catalogue", "core/one", {"id": "one", "body": "b", "path": "p"}, actor="a")

    resp = client.get(f"{CLASSES}/{cls}/resources/core/one/vars", headers=admin_headers)

    assert (resp.status_code, resp.json().get("code")) == (status, code), resp.text


@pytest.mark.parametrize("scoped", [True, False], ids=["org_bound", "every_org"])
@pytest.mark.parametrize(
    ("name", "text", "status"),
    [("torn", "org: [\n", 404), ("torn", "org: [acme]\n", 404), ("torn off", "org: acme\n", 400)],
    ids=["not_yaml", "org_a_list", "invalid_name"],
)
def test_an_account_file_that_cant_be_read_is_left_out_of_the_listing(
    deploy, caller, name, text, status, scoped
):
    deploy.repo.publish({f"governance/rbac/accounts/{name}.yaml": text}, "a hand edit")
    reader = caller(scoped=scoped)

    shown = _names(reader.get(f"{CLASSES}/accounts/resources"))

    assert "ours" in shown
    assert name not in shown
    assert reader.get(f"{CLASSES}/accounts/resources/{name}/vars").status_code == status
