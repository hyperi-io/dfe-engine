#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_hunts_run_visibility.py
#  Purpose:      Hunt list rows carry run state, and run-now queues a fire
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""With no ClickHouse to answer, the hunts list still renders with empty run state
and a queued run reports 503 only where trying again can help, 500 for anything else.
"""

import time
from types import SimpleNamespace

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from dfe_engine.clickhouse.clickhouse_manager import ClickHouseManager
from dfe_engine.settings import DFESettings

pytestmark = pytest.mark.usefixtures("customer_orgs", "certutil_rule")

_HUNT = {
    "name": "visible_hunt",
    "display_name": "Visible Hunt",
    "cron": "*/5 * * * *",
    "global_target_table_name": "dfe.detection",
    "global_source_table_name": "dfe.main",
    "customers": ["org_a"],
    "rules": ["certutil"],
}


@pytest.fixture
def created_hunt(client, admin_headers):
    assert client.post("/api/v1/hunts", json=_HUNT, headers=admin_headers).status_code == 201
    try:
        yield _HUNT["name"]
    finally:
        client.delete(f"/api/v1/hunts/{_HUNT['name']}", headers=admin_headers)


def test_a_hunt_row_carries_its_run_state(client, admin_headers, created_hunt):
    resp = client.get("/api/v1/hunts", headers=admin_headers)
    assert resp.status_code == 200
    row = next(item for item in resp.json()["items"] if item["name"] == created_hunt)
    assert row["last_run"] is None
    assert row["running"] is False
    assert row["last_run_rows"] is None
    assert row["too_aggressive"] is False
    assert row["run_requested"] is False


@pytest.mark.parametrize(
    ("search", "found"),
    [("ORG_A", True), ("certut", True), ("no-such", False)],
    ids=["customer", "rule", "neither"],
)
def test_the_list_is_searched_by_customer_and_rule(
    client, admin_headers, created_hunt, search, found
):
    resp = client.get("/api/v1/hunts", params={"search": search}, headers=admin_headers)

    assert resp.status_code == 200, resp.text
    assert (created_hunt in [item["name"] for item in resp.json()["items"]]) is found


def test_next_due_is_derived_from_the_cron(client, admin_headers, created_hunt):
    now = int(time.time())
    row = next(
        item
        for item in client.get("/api/v1/hunts", headers=admin_headers).json()["items"]
        if item["name"] == created_hunt
    )
    # */5 -> a 300s interval, so the next fire is ahead of now and inside one interval.
    assert row["next_due"] > now
    assert row["next_due"] - now <= 300


def test_next_due_follows_the_configured_phase_spread(client, app, admin_headers, created_hunt):
    from dfe_engine.hunts.schedule import next_due, phase_offset

    assert phase_offset(created_hunt, 300, 0.05) != phase_offset(created_hunt, 300)
    app.state.settings.hunts.phase_spread_fraction = 0.05
    before = int(time.time())
    row = next(
        item
        for item in client.get("/api/v1/hunts", headers=admin_headers).json()["items"]
        if item["name"] == created_hunt
    )
    after = int(time.time())
    assert row["next_due"] in {next_due(created_hunt, 300, now, 0.05) for now in (before, after)}


def test_queueing_a_run_says_so_rather_than_claiming_it_ran(client, admin_headers, created_hunt):
    resp = client.post(f"/api/v1/hunts/{created_hunt}/run", headers=admin_headers)
    # No ClickHouse here, so the queue write cannot land. It must say that, not 202.
    assert resp.status_code == 503
    assert resp.json()["code"] == "coordination_unavailable"


def test_queueing_a_run_needs_the_execute_grant(client, viewer_headers, created_hunt):
    resp = client.post(f"/api/v1/hunts/{created_hunt}/run", headers=viewer_headers)
    assert resp.status_code == 403


class _RefusingDriver:
    """Driver-shaped client whose writes raise *fault*, like a ClickHouse that can't take one."""

    def __init__(self, fault: Exception) -> None:
        self._fault = fault

    def query(self, *args, **kwargs):
        return SimpleNamespace(result_rows=[])

    def command(self, *args, **kwargs):
        raise self._fault

    def close(self) -> None:
        return None


class _BrokenDriver:
    """Driver-shaped client with a programming fault - reachable, but the write is wrong."""

    def query(self, *args, **kwargs):
        return SimpleNamespace(result_rows=[])

    def command(self, *args, **kwargs):
        raise TypeError("command() got an unexpected keyword argument 'column_names'")

    def close(self) -> None:
        return None


@pytest.fixture
def install_driver():
    """Put a driver-shaped client under the engine's ClickHouse manager for one test."""
    ClickHouseManager.reset_instance()
    manager = ClickHouseManager.get_instance()

    def _install(driver) -> None:
        manager._client = driver

    yield _install
    ClickHouseManager.reset_instance()


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(ConnectionError("[Errno 111] Connection refused"), id="unreachable"),
        pytest.param(
            DatabaseError("Code: 285. DB::Exception: Number of alive replicas"), id="short"
        ),
    ],
)
def test_a_clickhouse_that_cannot_take_the_run_says_to_try_again(
    client, admin_headers, created_hunt, install_driver, monkeypatch, fault
):
    monkeypatch.setattr("dfe_engine.hunts.ch_coordinator._QUORUM_WAITS", ())
    install_driver(_RefusingDriver(fault))
    resp = client.post(f"/api/v1/hunts/{created_hunt}/run", headers=admin_headers)
    assert resp.status_code == 503
    assert resp.json()["code"] == "coordination_unavailable"
    assert "Try again shortly." in resp.json()["detail"]


def test_a_programming_fault_is_a_500_not_an_outage_claim(
    client, admin_headers, created_hunt, install_driver
):
    install_driver(_BrokenDriver())
    resp = client.post(f"/api/v1/hunts/{created_hunt}/run", headers=admin_headers)
    # ClickHouse answered the socket. Saying it is unreachable would be a lie.
    assert resp.status_code == 500
    assert resp.json()["code"] == "queue_failed"


class _CoordinationClient:
    """A ClickHouse client whose run-status row says whether the hunt is auto-disabled."""

    def __init__(self, hunt_id: str, disabled_at: int | None, reason: str = "") -> None:
        self._row = [hunt_id, 0, 0, 3, 1, 0, 0, 0, disabled_at, reason, ""]
        self.commands: list[dict] = []

    def query(self, sql: str, parameters: dict | None = None):
        if sql.startswith("SELECT h.hunt_id"):
            return type("Result", (), {"result_rows": [self._row]})()
        if parameters and "prefix" in parameters:
            return type("Result", (), {"result_rows": [["bad", "missed: too heavy"]]})()
        return type("Result", (), {"result_rows": [[3, 1]]})()

    def command(self, statement: str, parameters: dict):
        self.commands.append(parameters)


@pytest.fixture
def coordination(monkeypatch, created_hunt):
    """Install a coordination client for the created hunt, disabled or not."""
    from dfe_engine.api.v1 import hunts

    def _install(disabled_at: int | None, reason: str = "") -> _CoordinationClient:
        client = _CoordinationClient(created_hunt, disabled_at, reason)
        monkeypatch.setattr(hunts, "_data_database_client", lambda _settings: (client, "dfe"))
        return client

    return _install


def _update_body(**changes) -> dict:
    body = {k: v for k, v in _HUNT.items() if k != "name"}
    return {**body, **changes}


def test_a_hunt_row_carries_enabled_and_the_auto_disable(
    client, admin_headers, created_hunt, coordination
):
    coordination(1700000000, "resource_limit:241")
    row = next(
        item
        for item in client.get("/api/v1/hunts", headers=admin_headers).json()["items"]
        if item["name"] == created_hunt
    )
    assert row["enabled"] is True
    assert row["auto_disabled_at"] == 1700000000
    assert row["auto_disabled_reason"] == "resource_limit:241"


def test_a_hunt_saved_disabled_lists_as_disabled_and_keeps_the_field_in_its_detail(
    client, admin_headers, created_hunt
):
    resp = client.put(
        f"/api/v1/hunts/{created_hunt}", json=_update_body(enabled=False), headers=admin_headers
    )
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False
    row = next(
        item
        for item in client.get("/api/v1/hunts", headers=admin_headers).json()["items"]
        if item["name"] == created_hunt
    )
    assert row["enabled"] is False
    assert (
        client.get(f"/api/v1/hunts/{created_hunt}", headers=admin_headers).json()["enabled"]
        is False
    )


@pytest.mark.parametrize(
    "disabled_at", [1700000000, None], ids=["auto-disabled", "no-stop-on-the-table"]
)
def test_enabling_a_hunt_writes_the_clear_of_its_auto_disable(
    client, admin_headers, created_hunt, coordination, disabled_at
):
    ch = coordination(disabled_at, "resource_limit:241" if disabled_at else "")
    resp = client.put(
        f"/api/v1/hunts/{created_hunt}", json=_update_body(enabled=True), headers=admin_headers
    )
    assert resp.status_code == 200
    assert ch.commands == [{"hunt_id": f"{created_hunt}#stopped"}]


@pytest.mark.parametrize(
    ("changes", "disabled_at"),
    [
        ({"enabled": False}, 1700000000),
        ({"cron": "*/7 * * * *"}, 1700000000),
    ],
    ids=["saved-disabled", "an-edit-that-omits-enabled"],
)
def test_a_save_that_does_not_re_enable_an_auto_disabled_hunt_writes_no_state(
    client, admin_headers, created_hunt, coordination, changes, disabled_at
):
    ch = coordination(disabled_at, "resource_limit:241" if disabled_at else "")
    resp = client.put(
        f"/api/v1/hunts/{created_hunt}", json=_update_body(**changes), headers=admin_headers
    )
    assert resp.status_code == 200
    assert ch.commands == []


def test_a_clear_clickhouse_did_not_take_is_a_503_not_a_quiet_200(
    client, admin_headers, created_hunt, coordination, audit_events
):
    ch = coordination(1700000000, "resource_limit:241")

    def _refuse(*args, **kwargs):
        raise ConnectionError("[Errno 111] Connection refused")

    ch.command = _refuse
    resp = client.put(
        f"/api/v1/hunts/{created_hunt}", json=_update_body(enabled=True), headers=admin_headers
    )
    assert resp.status_code == 503
    assert resp.json()["code"] == "auto_disable_not_cleared"
    assert "Connection refused" not in resp.text
    assert any("Connection refused" in str(event.get("error")) for event in audit_events)


@pytest.mark.parametrize(("enabled", "cleared"), [(True, 1), (False, 0)])
def test_a_hunt_made_again_under_a_deleted_name_lifts_the_old_stop(
    client, admin_headers, created_hunt, coordination, enabled, cleared
):
    ch = coordination(1700000000, "resource_limit:241")
    gone = client.delete(f"/api/v1/hunts/{created_hunt}", headers=admin_headers)
    assert gone.status_code == 204, gone.text

    made = {**_HUNT, "name": created_hunt, "enabled": enabled}
    resp = client.post("/api/v1/hunts", json=made, headers=admin_headers)

    assert resp.status_code == 201, resp.text
    assert len(ch.commands) == cleared


def test_a_save_routed_to_a_review_branch_lifts_no_stop(created_hunt, coordination):
    from dfe_engine.api.v1.hunts import _clear_auto_disable
    from dfe_engine.gitcrud.routing import WriteOutcome

    ch = coordination(1700000000, "resource_limit:241")
    routed = WriteOutcome(changed=True, review_required=True, branch="dfe/hunt/x/1")
    settings = DFESettings(env="dev")
    _clear_auto_disable(settings, created_hunt, enabled=True, outcome=routed)
    assert ch.commands == []
    _clear_auto_disable(settings, created_hunt, enabled=True, outcome=WriteOutcome(changed=True))
    assert len(ch.commands) == 1


def test_an_edit_that_omits_enabled_keeps_a_hunt_disabled(client, admin_headers, created_hunt):
    off = client.put(
        f"/api/v1/hunts/{created_hunt}", json=_update_body(enabled=False), headers=admin_headers
    )
    assert off.status_code == 200
    assert off.json()["enabled"] is False
    edit = client.put(
        f"/api/v1/hunts/{created_hunt}",
        json=_update_body(cron="*/7 * * * *"),
        headers=admin_headers,
    )
    assert edit.status_code == 200
    assert edit.json()["enabled"] is False
    assert (
        client.get(f"/api/v1/hunts/{created_hunt}", headers=admin_headers).json()["enabled"]
        is False
    )


def test_the_detail_carries_the_runners_stop_so_a_direct_link_shows_it(
    client, admin_headers, created_hunt, coordination
):
    coordination(1700000000, "resource_limit:241")
    detail = client.get(f"/api/v1/hunts/{created_hunt}", headers=admin_headers).json()
    assert detail["enabled"] is True
    assert detail["auto_disabled_at"] == 1700000000
    assert detail["auto_disabled_reason"] == "resource_limit:241"
    assert detail["missed_rules"] == [{"rule_name": "bad", "reason": "missed: too heavy"}]


def test_a_direct_query_hunt_with_no_rules_is_a_detail_not_a_500():
    from dfe_engine.api.v1.hunts import HuntDetailResponse

    detail = HuntDetailResponse.from_stored_config(
        "stop_limit",
        {"cron": "* * * * *", "display_name": "Stop Limit", "query": "SELECT 1 WHERE {window}"},
    )
    assert detail.rules == []
    assert detail.query == "SELECT 1 WHERE {window}"
    assert detail.enabled is True


class _RunRowsClient:
    """A ClickHouse client whose one finished fire carries the given alert columns."""

    def __init__(self, hunt_id: str, alert: list) -> None:
        self._row = [hunt_id, 1700000000, "completed", 3, "", 12.0, 5, "", *alert]

    def query(self, sql: str, parameters: dict | None = None):
        rows = [[1]] if sql.startswith("SELECT count()") else [self._row]
        return type("Result", (), {"result_rows": rows})()


@pytest.fixture
def hunt_only_headers(app, client, admin_headers) -> dict[str, str]:
    """A caller who reads every hunt and rule, and holds no alert:read."""
    role = {"name": "run_reader", "permissions": ["hunt:read", "rule:read"]}
    assert client.post("/api/v1/auth/roles", json=role, headers=admin_headers).status_code == 201
    app.state.group_store.create("run-readers", roles=["run_reader"], members=["reader"])
    account = {
        "name": "Run Reader",
        "username": "reader",
        "password": "pw-reader-123456",
        "groups": ["run-readers"],
    }
    made = client.post("/api/v1/auth/accounts", json=account, headers=admin_headers)
    assert made.status_code == 201, made.text
    login = client.post(
        "/api/v1/auth/login", json={"username": "reader", "password": account["password"]}
    )
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.fixture
def listed_rule(client, admin_headers, created_hunt) -> str:
    """A second rule of the hunt, saved through the API so the rule routes read it."""
    rule = {
        "name": "listed",
        "display_name": "Listed",
        "severity": "high",
        "source": "main",
        "where_clause": "severity = 'high'",
        "estimate_cost": False,
    }
    made = client.post("/api/v1/rules", json=rule, headers=admin_headers)
    assert made.status_code == 201, made.text
    saved = client.put(
        f"/api/v1/hunts/{created_hunt}",
        json=_update_body(rules=["certutil", "listed"]),
        headers=admin_headers,
    )
    assert saved.status_code == 200, saved.text
    return rule["name"]


_MISSED = "ops answered 503; hunt channel 1 (0a1b2c3d) did not answer"


@pytest.mark.parametrize(
    ("caller", "columns", "shown"),
    [
        pytest.param(
            "viewer_headers",
            ["waiting", 2, _MISSED, ["ops", "hunt channel 1 (0a1b2c3d)"], 1700000060],
            {
                "state": "waiting",
                "tries": 2,
                "error": _MISSED,
                "waiting_for": ["ops", "hunt channel 1 (0a1b2c3d)"],
                "next_try_time": 1700000060,
            },
            id="waiting",
        ),
        pytest.param(
            "viewer_headers",
            ["sent", 1, "", [], 0],
            {"state": "sent", "tries": 1, "error": None, "waiting_for": [], "next_try_time": None},
            id="sent",
        ),
        pytest.param(
            "viewer_headers",
            ["failed", 5, "ops is disabled", [], 0],
            {
                "state": "failed",
                "tries": 5,
                "error": "ops is disabled",
                "waiting_for": [],
                "next_try_time": None,
            },
            id="failed",
        ),
        pytest.param(
            "hunt_only_headers",
            ["waiting", 2, _MISSED, ["ops", "hunt channel 1 (0a1b2c3d)"], 1700000060],
            {
                "state": "waiting",
                "tries": 2,
                "error": "answered 503; did not answer",
                "waiting_for": [],
                "next_try_time": 1700000060,
            },
            id="a_caller_who_may_not_see_destinations",
        ),
        pytest.param("viewer_headers", ["", 0, "", [], 0], None, id="no_alert_owed_or_old_row"),
    ],
)
def test_both_run_lists_show_what_became_of_the_alert(
    request, client, created_hunt, listed_rule, monkeypatch, caller, columns, shown
):
    from dfe_engine.api.v1 import hunts, rulesV2

    ch = _RunRowsClient(created_hunt, columns)
    for module in (hunts, rulesV2):
        monkeypatch.setattr(module, "_data_database_client", lambda _settings: (ch, "dfe"))
    headers = request.getfixturevalue(caller)
    for url in (
        f"/api/v1/hunts/{created_hunt}/executions",
        f"/api/v1/rules-v2/{listed_rule}/executions",
    ):
        resp = client.get(url, headers=headers)
        assert resp.status_code == 200, resp.text
        assert [item["alert"] for item in resp.json()["items"]] == [shown], url
