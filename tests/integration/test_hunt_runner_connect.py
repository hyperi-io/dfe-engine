#  Project:      dfe-engine
#  File:         tests/integration/test_hunt_runner_connect.py
#  Purpose:      The hunt runner backs off on a refused login until its user exists
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The runner's startup connect, against a ClickHouse that does not know its user yet.

The engine creates the runner's user, and the role its hunts run under, in a reconcile
that may land after the runner starts. The runner used to exit on the refused login and crash-loop its pod. Here
it has to back off, and connect on its own once the user is made.
"""

import os
import socket
import uuid

import clickhouse_connect
import pytest
from prometheus_client.parser import text_string_to_metric_families
from scalo.metrics import create_metrics

from dfe_engine.governance.ch.models import hunt_rule_role
from dfe_engine.governance.ch.reconciler import fence_tables
from dfe_engine.hunts.connect import connect_when_available
from dfe_engine.hunts.runner_cli import _connect_coordinator
from dfe_engine.hunts.runner_metrics import CLICKHOUSE_UNAVAILABLE, HuntRunnerMetrics
from dfe_engine.settings import (
    APISettings,
    ClickHouseResilienceSettings,
    ClickHouseSettings,
    DFESettings,
)

pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]

PASSWORD = "runner-probe-password"
# Sleeps the runner takes before the user is made. Each one is a refused login.
REFUSALS_BEFORE_THE_USER_EXISTS = 3
# Then before its role is made, and before it is granted. Each one is a refused role.
REFUSALS_BEFORE_THE_ROLE_EXISTS = 4
REFUSALS_BEFORE_THE_ROLE_IS_GRANTED = 5


def _unavailable(manager) -> dict[tuple[str, str], float]:
    counts: dict[tuple[str, str], float] = {}
    for family in text_string_to_metric_families(manager.metrics_text):
        for sample in family.samples:
            if sample.name == CLICKHOUSE_UNAVAILABLE:
                counts[(sample.labels["stage"], sample.labels["reason"])] = sample.value
    return counts


def test_a_refused_login_or_role_backs_off_and_connects_once_both_exist(ch_params, dfe_db):
    user = f"dfe_runner_probe_{uuid.uuid4().hex[:8]}"
    admin = clickhouse_connect.get_client(**ch_params)
    settings = DFESettings(
        clickhouse=ClickHouseSettings(
            host=ch_params["host"],
            port=ch_params["port"],
            username=user,
            password=PASSWORD,
            secure=False,
            data_database=dfe_db,
        ),
        api=APISettings(jwt_secret="test-secret-key-for-unit-tests-hmac32"),
    )
    manager = create_metrics("test", backend="prometheus", enable_auto_update=False)
    waits: list[float] = []

    def reconcile_in_steps(seconds: float) -> None:
        """The engine's reconcile landing while the runner waits."""
        waits.append(seconds)
        if len(waits) == REFUSALS_BEFORE_THE_USER_EXISTS:
            admin.command(f"CREATE USER `{user}` IDENTIFIED WITH sha256_password BY '{PASSWORD}'")
            admin.command(f"GRANT SELECT, INSERT ON `{dfe_db}`.* TO `{user}`")
        if len(waits) == REFUSALS_BEFORE_THE_ROLE_EXISTS:
            fence_tables(admin, database=dfe_db)
        if len(waits) == REFUSALS_BEFORE_THE_ROLE_IS_GRANTED:
            admin.command(f"GRANT {hunt_rule_role()} TO `{user}`")

    try:
        client, coord = connect_when_available(
            lambda: _connect_coordinator(settings),
            resilience=ClickHouseResilienceSettings(wait_initial=0.05, wait_max=0.2),
            metrics=HuntRunnerMetrics(manager),
            user=user,
            sleep=reconcile_in_steps,
        )
        try:
            assert client.query("SELECT currentUser()").result_rows == [(user,)]
            assert coord.active_count(0) == 0
            # A lease is per process, and two runners can share a host.
            assert coord.worker_id == f"{socket.gethostname()}:{os.getpid()}"
        finally:
            client.close()
    finally:
        admin.command(f"DROP USER IF EXISTS `{user}`")

    # scalo spreads each back-off step 20% either side.
    assert waits == pytest.approx([0.05, 0.1, 0.2, 0.2, 0.2], rel=0.2)
    assert _unavailable(manager) == {("connect", "authentication"): 3.0, ("connect", "role"): 2.0}
