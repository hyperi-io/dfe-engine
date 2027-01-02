#  Project:      dfe-engine
#  File:         tests/unit/test_hunts/test_schedule_publish.py
#  Purpose:      An engine hunt change reaches hunt_schedule, and a failed publish never fails it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The registry tells its change hook about every write that lands, and no other.

The publish itself runs against real ClickHouse in
``tests/integration/test_hunt_schedule_scaler.py``. Here a ClickHouse that cannot be
reached stands in for an outage: the hunt change has to stand.
"""

import threading
from collections.abc import Iterator
from pathlib import Path

import clickhouse_connect
import pytest

from dfe_engine.hunts import schedule_publish
from dfe_engine.hunts.hunt_config_registry import HuntConfigNotFoundError, HuntConfigRegistry
from dfe_engine.hunts.schedule_mode import ScheduleMode
from dfe_engine.hunts.schedule_publish import StoredHuntSchedule
from dfe_engine.settings import ClickHouseSettings, DFESettings, HuntsSettings
from dfe_engine.yaml_utils import yaml_dump_string

HUNT = {"cron": "*/5 * * * *", "query": "SELECT 1 WHERE {window}"}


@pytest.fixture
def changes() -> list[Path]:
    return []


@pytest.fixture
def registry(tmp_path, changes) -> Iterator[HuntConfigRegistry]:
    found = HuntConfigRegistry(hunts_directory=tmp_path / "hunts", on_change=changes.append)
    yield found
    found.close()


def test_each_kind_of_write_reports_the_hunt_directory_once(registry, changes):
    registry.save("a", HUNT)
    registry.save_many({"a": HUNT, "b": HUNT}, created_by="test", scope="org-x", summary="s")
    registry.delete("a")

    assert changes == [registry.directory] * 3


def test_a_delete_of_a_hunt_that_is_not_there_reports_nothing(registry, changes):
    with pytest.raises(HuntConfigNotFoundError):
        registry.delete("missing")

    assert changes == []


def _unreachable_clickhouse():
    return clickhouse_connect.get_client(host="127.0.0.1", port=1, connect_timeout=1)


def test_an_unreachable_clickhouse_does_not_fail_the_hunt_change(tmp_path):
    schedule = StoredHuntSchedule(
        DFESettings(env="test"), client=_unreachable_clickhouse, rules_dir=tmp_path / "rules"
    )
    registry = HuntConfigRegistry(hunts_directory=tmp_path / "hunts", on_change=schedule.publish)
    try:
        registry.save("a", HUNT)
        assert registry.get("a")["cron"] == HUNT["cron"]
        registry.delete("a")
        assert not registry.exists("a")
    finally:
        registry.close()
        schedule.close()


class _HeldClickHouse:
    """A ClickHouse that answers nobody until released, then refuses. Counts who asked."""

    def __init__(self) -> None:
        self.asked, self.release = threading.Semaphore(0), threading.Event()
        self.attempts: list[threading.Thread] = []
        self.publishers: list[StoredHuntSchedule] = []

    def __call__(self):
        self.attempts.append(threading.current_thread())
        self.asked.release()
        self.release.wait(10)
        raise ConnectionError("down")


@pytest.fixture
def held() -> Iterator[_HeldClickHouse]:
    clickhouse = _HeldClickHouse()
    yield clickhouse
    clickhouse.release.set()
    for publisher in clickhouse.publishers:  # cancels the retry a failed publish left
        publisher.close()
    for attempt in clickhouse.attempts:  # it logs its failure, which the next test could catch
        if attempt is not threading.current_thread():
            attempt.join(10)


def _schedule(
    tmp_path: Path, client, *, poll: float = 60, budget: float = 10
) -> StoredHuntSchedule:
    (tmp_path / "hunts").mkdir()
    schedule = StoredHuntSchedule(
        DFESettings(
            env="test",
            clickhouse=ClickHouseSettings(interactive_budget_seconds=budget),
            hunts=HuntsSettings(runner_poll_seconds=poll),
        ),
        client=client,
        rules_dir=tmp_path / "rules",
    )
    client.publishers.append(schedule)
    return schedule


def test_a_hunt_change_does_not_wait_for_clickhouse(tmp_path, held):
    schedule = _schedule(tmp_path, held)

    schedule.publish(tmp_path / "hunts")

    assert held.asked.acquire(timeout=10)
    assert held.attempts != [threading.current_thread()]


def test_changes_made_during_a_publish_share_the_next_one(tmp_path, held):
    schedule = _schedule(tmp_path, held)
    schedule.publish(tmp_path / "hunts")
    assert held.asked.acquire(timeout=10)

    for _ in range(5):
        schedule.publish(tmp_path / "hunts")
    held.release.set()
    schedule.close()

    assert len(held.attempts) == 2


def test_a_change_does_not_wait_for_the_retry_poll(tmp_path, held):
    held.release.set()
    schedule = _schedule(tmp_path, held)
    schedule._run(tmp_path / "hunts")

    schedule.publish(tmp_path / "hunts")
    schedule.close()

    assert len(held.attempts) == 2


def test_close_waits_for_the_attempt_in_flight_and_starts_no_retry(tmp_path, held):
    schedule = _schedule(tmp_path, held, poll=0.01)
    schedule.publish(tmp_path / "hunts")
    assert held.asked.acquire(timeout=10)

    closing = threading.Thread(target=schedule.close)
    closing.start()
    closing.join(0.2)
    waited = closing.is_alive()
    held.release.set()
    closing.join(10)
    schedule.publish(tmp_path / "hunts")

    assert waited
    assert not held.asked.acquire(timeout=0.2)


def test_close_gives_an_attempt_and_the_change_behind_it_a_budget_each(tmp_path, held):
    schedule = _schedule(tmp_path, held, budget=1)
    schedule.publish(tmp_path / "hunts")
    assert held.asked.acquire(timeout=10)
    schedule.publish(tmp_path / "hunts")

    closing = threading.Thread(target=schedule.close)
    closing.start()
    closing.join(1.5)
    waited = closing.is_alive()
    held.release.set()
    closing.join(10)

    assert waited
    assert len(held.attempts) == 2


def test_the_tree_is_held_for_the_hunt_files_and_never_for_clickhouse(tmp_path, monkeypatch):
    hunts, rules, tree = tmp_path / "hunts", tmp_path / "rules", threading.Lock()
    hunt = {
        "cron": "*/5 * * * *",
        "customers": ["demo"],
        "customer_tenant_ids": {"demo": ["t1"]},
        "rules": ["failed"],
    }
    rule = {
        "where_clause": "outcome = 'failure'",
        "source_table": "okta",
        "cel_filter": 'outcome == "failure"',
    }
    for path, document in ((hunts / "a.yaml", hunt), (rules / "failed.yaml", rule)):
        path.parent.mkdir()
        path.write_text(yaml_dump_string(document), encoding="utf-8")
    held, published = {"load": [], "columns": [], "write": []}, {}
    load = schedule_publish.load_specs

    class Client:
        def query(self, _sql):
            pass

    def loaded(*args, **kwargs):
        held["load"].append(tree.locked())
        return load(*args, **kwargs)

    def columns(**_kwargs):
        held["columns"].append(tree.locked())
        return {"_json"}

    def write(_client, _db, specs, _settings, *, mode):
        assert mode is ScheduleMode.SIMPLE
        held["write"].append(tree.locked())
        published.update(specs)

    monkeypatch.setattr(schedule_publish, "load_specs", loaded)
    monkeypatch.setattr(schedule_publish, "live_columns", columns)
    monkeypatch.setattr(schedule_publish, "publish_hunt_schedule", write)

    StoredHuntSchedule(
        DFESettings(env="test"), client=Client, rules_dir=rules, reading=lambda: tree
    )._run(hunts)

    assert held == {"load": [True, True], "columns": [False], "write": [False]}
    assert "_json" in published["a"].model_dump_json()


def test_an_outage_is_logged_when_it_starts_and_when_it_ends(tmp_path, monkeypatch, audit_events):
    hunts = tmp_path / "hunts"
    hunts.mkdir()
    (hunts / "a.yaml").write_text(yaml_dump_string(HUNT), encoding="utf-8")
    down = [True]

    class Client:
        def query(self, _sql):
            if down:
                raise ConnectionError("down")

    schedule = StoredHuntSchedule(DFESettings(env="test"), client=Client, rules_dir=tmp_path)
    monkeypatch.setattr(
        "dfe_engine.hunts.schedule_publish.publish_hunt_schedule", lambda *_a, mode: 0
    )
    for _ in range(3):
        schedule._run(hunts)
    down.clear()
    for _ in range(2):
        schedule._run(hunts)
    schedule.close()

    loaded = "hunt runs a direct query, so the per-run detection cap does not apply"
    assert [e["event"] for e in audit_events] == [
        "hunt_schedule not published, retrying every runner poll",
        loaded,
        "hunt_schedule published again",
        loaded,
    ]
