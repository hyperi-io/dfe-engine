#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_metrics.py
#  Purpose:      The instrument set the hunt runner registers, and what it records
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the runner reports about itself, asserted on the values, not the wiring.

The runner pod is never scraped - it pushes over the OTLP endpoint the chart
already wires - so the only thing worth asserting here is the set of instruments it
registers and the observation each record call produces. The ``dfe_`` namespace is
applied by scalo's manager, so it is asserted where it is chosen: in ``create``.
"""

from __future__ import annotations

import pytest

from dfe_engine.hunts import runner_metrics as hunt_metrics
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics
from tests.support.recording_metrics import Observation, RecordingManager


def test_the_whole_instrument_set_is_registered_up_front(manager):
    HuntRunnerMetrics(manager)

    assert manager.registered == [
        ("counter", "hunt_runs_total"),
        ("histogram", "hunt_run_duration_seconds"),
        ("counter", "hunt_rows_written_total"),
        ("counter", "hunt_overruns_total"),
        ("counter", "hunt_claims_total"),
        ("gauge", "hunt_backlog"),
        ("histogram", "hunt_tick_duration_seconds"),
        ("counter", "hunt_detections_capped_total"),
        ("counter", "hunt_detections_dropped_total"),
        ("counter", "hunt_clickhouse_unavailable_total"),
        ("counter", "hunt_fire_failures_total"),
        ("counter", "hunt_fires_held_total"),
        ("counter", "hunt_safe_horizon_deferrals_total"),
        ("histogram", "hunt_safe_horizon_deferrals_per_fire"),
        ("counter", "hunt_safe_horizon_cap_reached_total"),
        ("counter", "hunt_safe_horizon_cap_ran_with_target_lag_total"),
        ("counter", "hunt_safe_horizon_unreadable_total"),
        ("histogram", "hunt_safe_horizon_seconds_behind"),
        ("histogram", "hunt_safe_horizon_query_duration_seconds"),
        ("counter", "hunt_overlap_rows_reread_total"),
        ("counter", "hunt_duplicates_skipped_total"),
        ("histogram", "hunt_detection_latency_seconds"),
        ("gauge", "hunt_smoothing_enabled"),
        ("gauge", "hunt_smoothing_flatness"),
        ("gauge", "hunt_smoothing_objective"),
        ("gauge", "hunt_cost_mem_bytes"),
        ("gauge", "hunt_cost_duration_ms"),
        ("gauge", "hunt_phase_offset"),
        ("counter", "hunt_phase_shift_total"),
        ("gauge", "hunt_observed_overlap_peak"),
        ("gauge", "hunt_observed_mem_peak_bytes"),
        ("gauge", "hunt_observed_cpu_wait_seconds"),
        ("counter", "hunt_autodisabled_total"),
        ("gauge", "hunt_rules_missed"),
        ("counter", "hunt_alerts_total"),
    ]


def test_a_clickhouse_refusal_counts_by_stage_and_reason(manager):
    HuntRunnerMetrics(manager).clickhouse_unavailable(stage="connect", reason="authentication")

    assert manager.observed("hunt_clickhouse_unavailable_total") == [
        Observation(
            "hunt_clickhouse_unavailable_total",
            {"stage": "connect", "reason": "authentication"},
            "inc",
            1,
        )
    ]


def test_no_backend_registers_nothing_and_records_nothing():
    metrics = HuntRunnerMetrics()

    assert metrics.enabled is False
    # Every record call is a no-op rather than an AttributeError on a missing
    # instrument: this is the state the one-shot materialise command runs in.
    metrics.run_completed("h", duration_seconds=1.0)
    metrics.run_failed("h", duration_seconds=1.0)
    metrics.rows_written("h", 5)
    metrics.rules_missed("h", 1)
    metrics.overrun("h")
    metrics.claim("h", won=True)
    metrics.backlog(3)
    metrics.tick_completed(0.2)
    metrics.detections_capped("h", "r", dropped=4)
    metrics.clickhouse_unavailable(stage="tick", reason="connection")
    metrics.fire_failed("h", reason="not_found")
    metrics.fire_held("h")
    metrics.smoothing_enabled(True)
    metrics.smoothing_cycle(flatness=1.0, objective=0.0)
    metrics.hunt_cost("h", mem_bytes=1.0, duration_ms=1.0)
    metrics.phase_offset("h", 1)
    metrics.phase_shift("h", 1)
    metrics.auto_disabled("h", reason="resource_limit:241")


def test_the_rules_missed_are_the_last_fires(manager):
    metrics = HuntRunnerMetrics(manager)
    for count in (3, 1):
        metrics.rules_missed("h", count)

    assert manager.observed("hunt_rules_missed") == [
        Observation("hunt_rules_missed", {"hunt_id": "h"}, "set", count) for count in (3, 1)
    ]


def test_a_completed_fire_counts_once_and_records_its_duration(manager):
    HuntRunnerMetrics(manager).run_completed("brute-force", duration_seconds=2.5)

    assert manager.observed("hunt_runs_total") == [
        Observation("hunt_runs_total", {"hunt_id": "brute-force", "outcome": "success"}, "inc", 1)
    ]
    assert manager.observed("hunt_run_duration_seconds") == [
        Observation("hunt_run_duration_seconds", {"hunt_id": "brute-force"}, "observe", 2.5)
    ]


def test_a_failed_fire_is_the_same_counter_under_a_different_outcome(manager):
    HuntRunnerMetrics(manager).run_failed("brute-force", duration_seconds=0.5)

    assert manager.observed("hunt_runs_total") == [
        Observation("hunt_runs_total", {"hunt_id": "brute-force", "outcome": "failure"}, "inc", 1)
    ]
    # A failure is still timed: a hunt that dies after ten minutes and one that dies
    # immediately are different faults.
    assert manager.observed("hunt_run_duration_seconds") == [
        Observation("hunt_run_duration_seconds", {"hunt_id": "brute-force"}, "observe", 0.5)
    ]


def test_the_rows_a_fire_wrote_are_counted_as_the_hunts_output(manager):
    HuntRunnerMetrics(manager).rows_written("brute-force", 7)

    assert manager.observed("hunt_rows_written_total") == [
        Observation("hunt_rows_written_total", {"hunt_id": "brute-force"}, "inc", 7)
    ]


def test_a_claim_records_whether_this_worker_won_it(manager):
    metrics = HuntRunnerMetrics(manager)

    metrics.claim("a", won=True)
    metrics.claim("b", won=False)

    assert [o.labels for o in manager.observed("hunt_claims_total")] == [
        {"hunt_id": "a", "outcome": "won"},
        {"hunt_id": "b", "outcome": "lost"},
    ]


def test_an_overrun_is_counted_per_hunt(manager):
    HuntRunnerMetrics(manager).overrun("slow-hunt")

    assert manager.observed("hunt_overruns_total") == [
        Observation("hunt_overruns_total", {"hunt_id": "slow-hunt"}, "inc", 1)
    ]


def test_the_backlog_is_set_absolutely_rather_than_incremented(manager):
    metrics = HuntRunnerMetrics(manager)

    metrics.backlog(4)
    metrics.backlog(1)

    assert manager.observed("hunt_backlog") == [
        Observation("hunt_backlog", {}, "set", 4),
        Observation("hunt_backlog", {}, "set", 1),
    ]


def test_a_tick_records_its_own_length(manager):
    HuntRunnerMetrics(manager).tick_completed(0.75)

    assert manager.observed("hunt_tick_duration_seconds") == [
        Observation("hunt_tick_duration_seconds", {}, "observe", 0.75)
    ]


def test_a_capped_rule_counts_once_and_adds_what_it_dropped(manager):
    HuntRunnerMetrics(manager).detections_capped("brute-force", "ssh_fail", dropped=250)

    labels = {"hunt_id": "brute-force", "rule_id": "ssh_fail"}
    assert manager.observed("hunt_detections_capped_total") == [
        Observation("hunt_detections_capped_total", labels, "inc", 1)
    ]
    assert manager.observed("hunt_detections_dropped_total") == [
        Observation("hunt_detections_dropped_total", labels, "inc", 250)
    ]


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (
            lambda m: m.smoothing_enabled(True),
            [Observation("hunt_smoothing_enabled", {}, "set", 1)],
        ),
        (
            lambda m: m.smoothing_enabled(False),
            [Observation("hunt_smoothing_enabled", {}, "set", 0)],
        ),
        (
            lambda m: m.smoothing_cycle(flatness=1.25, objective=42.0),
            [
                Observation("hunt_smoothing_flatness", {}, "set", 1.25),
                Observation("hunt_smoothing_objective", {}, "set", 42.0),
            ],
        ),
        (
            lambda m: m.hunt_cost("h", mem_bytes=2048.0, duration_ms=150.0),
            [
                Observation("hunt_cost_mem_bytes", {"hunt_id": "h"}, "set", 2048.0),
                Observation("hunt_cost_duration_ms", {"hunt_id": "h"}, "set", 150.0),
            ],
        ),
        (
            lambda m: m.phase_offset("h", 90),
            [Observation("hunt_phase_offset", {"hunt_id": "h"}, "set", 90)],
        ),
        (
            lambda m: m.phase_shift("h", 120),
            [
                Observation("hunt_phase_shift_total", {"hunt_id": "h"}, "inc", 1),
                Observation("hunt_phase_offset", {"hunt_id": "h"}, "set", 120),
            ],
        ),
        (
            lambda m: m.auto_disabled("h", reason="resource_limit:241"),
            [
                Observation(
                    "hunt_autodisabled_total",
                    {"hunt_id": "h", "reason": "resource_limit:241"},
                    "inc",
                    1,
                )
            ],
        ),
        (
            lambda m: m.alert_tried("h", outcome="sent"),
            [Observation("hunt_alerts_total", {"hunt_id": "h", "outcome": "sent"}, "inc", 1)],
        ),
    ],
    ids=["enabled-on", "enabled-off", "cycle", "cost", "offset", "shift", "auto-disabled", "alert"],
)
def test_the_smoothing_record_calls_produce_their_observations(manager, call, expected):
    call(HuntRunnerMetrics(manager))

    assert manager.observations == expected


def test_create_asks_scalo_for_the_products_own_metric_namespace(monkeypatch):
    """The runner's metrics carry the same dfe_ prefix as the rest of the product."""
    asked: dict[str, object] = {}

    fake = RecordingManager()

    def _fake_create_metrics(app_name, metric_prefix=""):
        asked["app_name"] = app_name
        asked["metric_prefix"] = metric_prefix
        fake.metric_prefix = metric_prefix
        return fake

    monkeypatch.setattr("scalo.metrics.create_metrics", _fake_create_metrics)

    metrics = hunt_metrics.create()

    assert asked == {"app_name": "dfe-hunt-runner", "metric_prefix": "dfe"}
    assert metrics.enabled is True


def test_create_registers_the_process_gauges_without_the_products_prefix(monkeypatch):
    """The dashboard reads process_resident_memory_bytes bare, and the runner's own metrics keep dfe_."""
    fake = RecordingManager()

    def _fake_create_metrics(app_name, metric_prefix=""):
        fake.metric_prefix = metric_prefix
        return fake

    monkeypatch.setattr("scalo.metrics.create_metrics", _fake_create_metrics)

    hunt_metrics.create()

    gauges = {name for kind, name in fake.registered if kind == "observable_gauge"}
    identity = {name for kind, name in fake.registered if kind == "gauge"}
    assert "process_resident_memory_bytes" in gauges
    assert [name for name in gauges if name.startswith("dfe_")] == []
    # The engine reads liveness from info and uptime from start_time_seconds
    assert {"info", "start_time_seconds"} <= identity
    assert fake.metric_prefix == "dfe"
