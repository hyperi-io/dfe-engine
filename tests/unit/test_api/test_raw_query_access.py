#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_raw_query_access.py
#  Purpose:      Only the admin role reaches the raw query route, which runs no SQL
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""POST /api/v1/queries/raw lists a storage datasource.

A role holding ``query:execute`` or ``query:*`` reads through parameterised views
only. The raw route answers to ``raw_query:execute``, which no built-in role but
``admin`` holds. An unknown datasource is refused with 400 after the permission
check, so a 400 proves the caller got past it. ClickHouse and the engine's own
files are two.
"""

import boto3
import pytest
from moto import mock_aws

from dfe_engine.auth.rbac_scopes import casbin_scopes_for_role_configuration, scopes_dict
from dfe_engine.auth.roles import RoleConfig
from tests.support.accounts import session_token

RAW = "/api/v1/queries/raw"
BODY = {"datasource": "clickhouse:default", "query": "SELECT currentUser()"}


def _session_holding(app, api_settings, role: str) -> dict[str, str]:
    """Headers for a fresh account whose only group grants *role* system-wide."""
    name = f"raw-probe-{role.replace('_', '-')}"
    app.state.group_store.create(f"{name}-group", roles=[role], members=[name])
    app.state.account_store.create(name, "raw-probe-password-2026", groups=[f"{name}-group"])
    token = session_token(app, api_settings, {"sub": name})
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    "role", ["data_viewer", "data_analyst_viewer", "org_viewer", "data_analyst", "infra_admin"]
)
def test_a_role_below_admin_is_refused(client, app, api_settings, role):
    resp = client.post(RAW, json=BODY, headers=_session_holding(app, api_settings, role))

    assert resp.status_code == 403, resp.text
    assert "raw_query:execute" in resp.text


@pytest.mark.parametrize("datasource", ["clickhouse:default", "file:default", "file:/etc"])
def test_a_datasource_that_is_no_object_store_is_refused(client, admin_headers, datasource):
    resp = client.post(RAW, json=BODY | {"datasource": datasource}, headers=admin_headers)

    assert resp.status_code == 400, resp.text
    assert resp.json()["code"] == "invalid_datasource"


@pytest.mark.parametrize(
    ("options", "want"), [({"limit": 2}, 2), ({}, 3)], ids=["asked", "default"]
)
def test_a_listing_stops_at_its_limit(client, app, admin_headers, monkeypatch, options, want):
    monkeypatch.setattr(app.state.settings.query_views, "default_limit", 3)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="listed")
        for name in "abcd":
            s3.put_object(Bucket="listed", Key=name)

        resp = client.post(
            RAW,
            json={"datasource": "s3:listed", "query": "", "options": options},
            headers=admin_headers,
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert ([row["name"] for row in body["rows"]], body["has_more"]) == (list("abc")[:want], True)


@pytest.mark.parametrize("extra", [0, 1], ids=["at_the_limit", "one_over"])
def test_a_listing_at_the_default_limit_says_if_there_are_more(client, app, admin_headers, extra):
    limit = app.state.settings.query_views.default_limit
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="listed")
        for number in range(limit + extra):
            s3.put_object(Bucket="listed", Key=f"{number:04}")

        resp = client.post(
            RAW, json={"datasource": "s3:listed", "query": ""}, headers=admin_headers
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (limit, len(body["rows"]), body["has_more"]) == (1000, 1000, bool(extra))


def test_a_view_role_still_executes_views(client, app, api_settings):
    """The view route keeps query:execute. Only the raw route moved."""
    headers = _session_holding(app, api_settings, "data_viewer")

    resp = client.post("/api/v1/queries/views/analytics/test/execute", json={}, headers=headers)

    # No view executor in the unit app: 503 is past the permission check.
    assert resp.status_code == 503, resp.text


@pytest.mark.parametrize(
    ("scope", "want"),
    [("raw_query_execute", "raw_query:execute"), ("query_direct", "query:direct")],
)
def test_only_the_admin_builtin_role_grants_the_action(scope, want):
    config = RoleConfig.load_builtin()
    action = scopes_dict[scope]

    granting = [name for name in config.roles if config.has_permission(name, action)]

    assert action == want
    assert granting == ["admin"]


def test_the_action_is_in_the_role_editor_catalogue():
    assert {"raw_query:execute", "query:direct"} <= set(casbin_scopes_for_role_configuration())
