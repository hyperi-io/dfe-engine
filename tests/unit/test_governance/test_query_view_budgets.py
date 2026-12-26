#  Project:      dfe-engine
#  File:         tests/unit/test_governance/test_query_view_budgets.py
#  Purpose:      The query_views budgets reach the restricted reader's settings profile
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""query_views.max_rows_to_read, max_memory_usage and max_execution_time set the reader's profile.

The views run as dfe_query_reader, so its settings profile is the consumption
envelope an operator configures through these three keys.
"""

import pytest

from dfe_engine.governance.ch.bootstrap import service_roles_for
from dfe_engine.governance.ch.render import render_service_role
from dfe_engine.settings import DFESettings, QueryViewSettings


def _reader(settings: DFESettings):
    (reader,) = [r for r in service_roles_for(settings) if r.name == "query_reader"]
    return reader


@pytest.mark.parametrize(
    ("budgets", "rendered"),
    [
        pytest.param(
            {"max_rows_to_read": 123, "max_memory_usage": 456, "max_execution_time": 7},
            [
                "max_execution_time = 7 MIN 1 MAX 60,",
                "max_memory_usage = 456 MIN 1 MAX 456,",
                "max_rows_to_read = 123,",
            ],
            id="configured",
        ),
        pytest.param(
            {},
            [
                "max_execution_time = 30 MIN 1 MAX 60,",
                "max_memory_usage = 2147483648 MIN 1 MAX 2147483648,",
                "max_rows_to_read = 10000000,",
            ],
            id="defaults",
        ),
        pytest.param(
            {"max_execution_time": 120, "max_memory_usage": 8589934592},
            [
                "max_execution_time = 120 MIN 1 MAX 120,",
                "max_memory_usage = 8589934592 MIN 1 MAX 8589934592,",
            ],
            id="above-the-catalogue-ceiling",
        ),
    ],
)
def test_the_reader_profile_carries_the_configured_budgets(budgets, rendered):
    settings = DFESettings(env="dev", query_views=QueryViewSettings(**budgets))

    # Every item then ends in a comma, so `MAX 60,` cannot match `MAX 600,`.
    ddl = "\n".join(s + "," for s in render_service_role(_reader(settings)))

    for setting in rendered:
        assert setting in ddl


def test_only_the_reader_changes():
    settings = DFESettings(env="dev", query_views=QueryViewSettings(max_rows_to_read=1))
    from dfe_engine.governance.ch.models import default_service_roles

    others = [r for r in service_roles_for(settings) if r.name != "query_reader"]
    assert others == [r for r in default_service_roles() if r.name != "query_reader"]


def test_a_reader_budget_of_zero_seconds_is_refused():
    """Zero is unlimited to ClickHouse, which the reader's time constraint forbids."""
    with pytest.raises(ValueError, match="max_execution_time"):
        QueryViewSettings(max_execution_time=0)


def test_a_view_request_cannot_ask_for_longer_than_the_reader_budget():
    from dfe_engine.query.executor import view_timeout_ceiling

    qv = QueryViewSettings(max_timeout=300, max_execution_time=30)
    assert view_timeout_ceiling(qv) == 30
