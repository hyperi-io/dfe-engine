#  Project:      dfe-engine
#  File:         tests/integration/test_clickhouse_json_dates.py
#  Purpose:      Every engine client keeps a date inside JSON as the text that was sent
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A rule reads a JSON path as a String, so a date in JSON has to stay one."""

import json
import uuid
from collections.abc import Generator

import clickhouse_connect
import pytest

from dfe_engine.hunts.runner_cli import _build_ch
from dfe_engine.query.datasources.clickhouse import ClickHouseAdapter
from dfe_engine.settings import DFESettings

pytestmark = pytest.mark.integration

DATES = {
    "zulu": "2026-01-02T03:04:05.385Z",
    "offset": "2026-01-02T03:04:05+11:00",
    "space": "2026-01-02 03:04:05",
    "day": "2026-01-02",
}


@pytest.fixture
def settings(ch_params) -> DFESettings:
    settings = DFESettings(env="test")
    for field in ("host", "port", "username", "password", "secure"):
        setattr(settings.clickhouse, field, ch_params[field])
    return settings


@pytest.fixture
def reader_settings(ch_client, settings) -> Generator[DFESettings]:
    """The settings of a deployment whose view reader is held at ``readonly=2``."""
    user = f"reader_{uuid.uuid4().hex[:8]}"
    password = uuid.uuid4().hex
    ch_client.command(
        f"CREATE USER {user} IDENTIFIED BY '{password}' SETTINGS readonly = 2 READONLY"
    )
    settings.query_views.restricted_user = user
    settings.query_views.restricted_password = password
    try:
        yield settings
    finally:
        ch_client.command(f"DROP USER IF EXISTS {user}")


def _types(client) -> set[str]:
    """The type ClickHouse gives each path of ``DATES`` cast from text to JSON."""
    columns = ", ".join(f"dynamicType(j.{path})" for path in DATES)
    sql = f"SELECT {columns} FROM (SELECT CAST({{doc:String}} AS JSON) AS j)"
    return set(client.query(sql, parameters={"doc": json.dumps(DATES)}).result_rows[0])


class TestDatesInJsonStayText:
    def test_the_drivers_own_defaults_do_not(self, ch_params):
        client = clickhouse_connect.get_client(**ch_params)
        try:
            assert _types(client) != {"String"}
        finally:
            client.close()

    def test_through_the_managers_client(self, manager_client):
        assert _types(manager_client) == {"String"}

    def test_through_the_hunt_runners_client(self, settings):
        client, _ = _build_ch(settings)
        try:
            assert _types(client) == {"String"}
        finally:
            client.close()

    def test_through_the_view_readers_client(self, reader_settings):
        adapter = ClickHouseAdapter("default")
        try:
            assert _types(adapter.get_restricted_client(reader_settings)) == {"String"}
        finally:
            adapter.close()
