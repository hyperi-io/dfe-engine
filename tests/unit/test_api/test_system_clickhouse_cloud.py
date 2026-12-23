#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_system_clickhouse_cloud.py
#  Purpose:      Starting and stopping the ClickHouse Cloud service is audited under the caller
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A billable start or stop names who asked for it in the audit line."""

from collections.abc import Iterator

import pytest
from scalo.logger import logger

from dfe_engine.clickhouse import cloud
from dfe_engine.clickhouse.cloud import CloudServiceStatus

URL = "/api/v1/system/clickhouse-cloud"


class _Service:
    """The management API, answering with the state each call would leave."""

    def __init__(self, _config) -> None:
        pass

    def start(self) -> CloudServiceStatus:
        return CloudServiceStatus(id="svc-1", name="dfe", state="running")

    def stop(self) -> CloudServiceStatus:
        return CloudServiceStatus(id="svc-1", name="dfe", state="stopped")


@pytest.fixture
def configured(app, monkeypatch) -> None:
    config = app.state.settings.clickhouse.cloud
    config.api_key_id = "key"
    config.api_key_secret = "secret"
    monkeypatch.setattr(cloud, "CloudService", _Service)


@pytest.fixture
def audit() -> Iterator[list[dict]]:
    lines: list[dict] = []

    def keep(message) -> None:
        record = message.record
        if record["message"].startswith("resource.clickhouse_cloud."):
            lines.append({"event": record["message"], **record["extra"]})

    sink = logger.add(keep, level="INFO")
    yield lines
    logger.remove(sink)


@pytest.mark.parametrize(
    ("verb", "event"),
    [("start", "started"), ("stop", "stopped")],
)
def test_a_start_or_stop_is_audited_under_the_caller(
    client, admin_headers, configured, audit, verb, event
):
    response = client.post(f"{URL}/{verb}", headers=admin_headers)

    assert response.status_code == 200, response.text
    [line] = audit
    assert line["event"] == f"resource.clickhouse_cloud.{event}"
    assert line["admin_id"] == "admin"
    assert line["resource_name"] == "dfe"


@pytest.mark.parametrize("verb", ["start", "stop"])
def test_a_caller_without_the_grant_starts_nothing_and_leaves_no_audit_line(
    client, viewer_headers, configured, audit, verb
):
    response = client.post(f"{URL}/{verb}", headers=viewer_headers)

    assert response.status_code == 403
    assert audit == []
