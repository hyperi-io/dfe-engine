#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_routes_read_the_apps_settings.py
#  Purpose:      A route reads the settings the app was built with, never a fresh load
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""``create_app(settings=custom)`` is what its routes act on, ClickHouse routes included."""

import pytest

from dfe_engine.api.v1 import hunts, queries
from dfe_engine.governance import ch as governance_ch


class _Down(Exception):
    pass


@pytest.fixture
def seen(app, monkeypatch) -> list:
    """The settings each ClickHouse client lookup was handed, with the lookup failing."""
    handed: list = []

    def lookup(settings, *_args, **_kwargs):
        handed.append(settings)
        raise _Down

    monkeypatch.setattr(hunts, "get_clickhouse_client", lookup)
    monkeypatch.setattr(queries, "get_clickhouse_client", lookup)
    monkeypatch.setattr(governance_ch, "ch_admin_client", lookup)
    return handed


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        pytest.param("GET", "/api/v1/hunts/status", 200, id="hunt-engine-status"),
        pytest.param("GET", "/api/v1/queries/cost-leaderboard", 503, id="cost-leaderboard"),
        pytest.param("POST", "/api/v1/governance/ch-rbac/reconcile", 503, id="ch-rbac-reconcile"),
    ],
)
def test_a_clickhouse_route_is_handed_the_settings_the_app_was_built_with(
    app, client, admin_headers, seen, method, path, status
):
    response = client.request(method, path, headers=admin_headers)

    assert response.status_code == status, response.text
    assert seen == [app.state.settings]
