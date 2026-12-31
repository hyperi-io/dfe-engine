#  Project:      dfe-engine
#  File:         tests/integration/test_hunt_alert_resend.py
#  Purpose:      A hunt's alert a destination missed is sent again, from its run row
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Alert resends on real ClickHouse, to real HTTP listeners.

Each runner is built as the runner CLI builds it, over a hunt file on disk. Only the
clock is the test's, so a wait of an hour or a day is a step of it.
"""

import json
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from clickhouse_connect.driver.exceptions import OperationalError

from dfe_engine.hunts.alert import (
    AlertConfig,
    AlertDestination,
    AlertDestinationRegistry,
    AlertDispatcher,
)
from dfe_engine.hunts.alert_resend import RunAlerts
from dfe_engine.hunts.ch_coordinator import ALERT_MARK, RULE_MARK, ChCoordinator
from dfe_engine.hunts.delivery import DispatcherFactory, MatchNotifier
from dfe_engine.hunts.hunt_spec import HuntStatement
from dfe_engine.hunts.run_alert import AlertStatus
from dfe_engine.hunts.run_status import AlertState, read_rule_executions
from dfe_engine.hunts.runner import HuntFailures, HuntRunner
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics
from dfe_engine.hunts.schedule import current_fire, due_count
from dfe_engine.hunts.spec_loader import hunt_alerts, load_specs
from dfe_engine.hunts.worker import HuntWorker
from dfe_engine.secrets import build_secrets
from dfe_engine.settings import ALERT_RETRY_SECONDS, SecretsSettings
from tests.support.lab_clock import LabClock
from tests.support.webhook import Webhook

HUNT = "logons"
INTERVAL = 600


class _Stopped(BaseException):
    """Ends a runner where a killed process would: nothing in it catches this."""


class _FaultyClient:
    """The real client, raising *fault* in place of the first statement that holds *marker*.

    With *gone* every later statement raises it too, as when ClickHouse has gone away.
    """

    def __init__(self, ch: Any, marker: str, fault: BaseException, *, gone: bool = False) -> None:
        self._ch = ch
        self._marker = marker
        self._fault = fault
        self._gone = gone
        self._hit = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    def _send(self, call: Callable[..., Any], text: str, *args: Any, **kwargs: Any) -> Any:
        met = not self._hit and self._marker in text
        self._hit = self._hit or met
        if met or (self._hit and self._gone):
            raise self._fault
        return call(*args, **kwargs)

    def insert(self, table: str, data: Any, **kwargs: Any) -> Any:
        return self._send(self._ch.insert, f"{table} {data}", table, data, **kwargs)

    def command(self, sql: str, **kwargs: Any) -> Any:
        return self._send(self._ch.command, sql, sql, **kwargs)

    def query(self, sql: str, **kwargs: Any) -> Any:
        return self._send(self._ch.query, sql, sql, **kwargs)


class _Renewals:
    """The real client, noting which claims are being renewed as each run row is written."""

    def __init__(self, ch: Any) -> None:
        self._ch = ch
        self.seen: list[set[str]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    def command(self, sql: str, **kwargs: Any) -> Any:
        if _RUN in sql:
            self.seen.append({thread.name for thread in threading.enumerate()})
        return self._ch.command(sql, **kwargs)


# What each write is told by: the hunt's watermark, a fire's row, that row's alert, a stop.
_WATERMARK = f"hunt_watermark [['{HUNT}',"
_RUN = ".hunt_run ("
_ALERT = ".hunt_run SELECT"
_STOP = f"hunt_state [['{HUNT}#stopped'"


class _Row(NamedTuple):
    status: str
    rows_written: int
    alert_status: str
    tries: int
    error: str
    owed: str


class _Lab:
    """One hunt over a source table, and as many runners as a test starts."""

    def __init__(self, ch: Any, db: str, tmp_path: Path) -> None:
        self.ch = ch
        self.db = db
        self.hunt_dir = tmp_path / "hunts"
        self.hunt_dir.mkdir()
        secrets = SecretsSettings(provider="file", path=str(tmp_path / "secrets"))
        self.registry = AlertDestinationRegistry(secrets=build_secrets(secrets))
        self.fire = current_fire(HUNT, INTERVAL, 100_000)
        self.now = self.fire + 1
        for table in (
            "src (timestamp_load Int64, ev String) ENGINE = MergeTree ORDER BY timestamp_load",
            "tgt (ev String) ENGINE = MergeTree ORDER BY ev",
        ):
            ch.command(f"CREATE TABLE `{db}`.{table}")

    def hunt(
        self,
        *channels: str,
        destinations: tuple[str, ...] = (),
        enabled: bool = True,
        name: str = HUNT,
    ) -> None:
        """Write the file of the hunt *name*."""
        query = f"INSERT INTO `{self.db}`.tgt SELECT ev FROM `{self.db}`.src WHERE {{window}}"
        (self.hunt_dir / f"{name}.yaml").write_text(
            f"schedule: {{interval: {INTERVAL}s}}\n"
            f'query: "{query}"\n'
            "timestamp_field: timestamp_load\n"
            f"enabled: {str(enabled).lower()}\n"
            "alerts:\n"
            f"  channels: [{', '.join(channels)}]\n"
            f"  destinations: [{', '.join(destinations)}]\n",
            encoding="utf-8",
        )

    def fails(self) -> str:
        """A statement that raises on any event of the window."""
        return (
            f"INSERT INTO `{self.db}`.tgt SELECT toString(throwIf(1)) "
            f"FROM `{self.db}`.src WHERE {{window}}"
        )

    def copies(self, tail: str = "") -> str:
        """A statement that copies each event of the window the target doesn't hold."""
        return (
            f"INSERT INTO `{self.db}`.tgt SELECT ev FROM `{self.db}`.src "
            f"WHERE {{window}} AND ev NOT IN (SELECT ev FROM `{self.db}`.tgt){tail}"
        )

    def timed(self, ch: Any) -> LabClock:
        return LabClock(ch, lambda: self.now)

    def coordinator(self, worker_id: str, ch: Any = None, skew: int = 0) -> ChCoordinator:
        """A runner's coordinator, its own clock *skew* seconds ahead of ClickHouse's."""
        return ChCoordinator(
            self.timed(ch or self.ch),
            database=self.db,
            worker_id=worker_id,
            clock=lambda: self.now + skew,
            sleep=lambda _s: None,
            monotonic=lambda: 0.0,
        )

    def runner(
        self,
        worker_id: str = "w1",
        *,
        limit: int = ALERT_RETRY_SECONDS,
        dispatcher: DispatcherFactory = AlertDispatcher,
        failures: HuntFailures | None = None,
        queries: Sequence[str] = (),
        ch: Any = None,
        skew: int = 0,
        sleep: Callable[[float], None] = lambda _s: None,
    ) -> HuntRunner:
        coord = self.coordinator(worker_id, ch, skew)
        coord.ensure_schema()
        worker = HuntWorker(
            ch or self.ch,
            coord,
            notifier=MatchNotifier(self.registry, dispatcher_factory=dispatcher),
            alert_retry_seconds=limit,
            alerts_of=partial(hunt_alerts, self.hunt_dir),
            sleep=sleep,
        )
        specs = load_specs(self.hunt_dir)
        if queries:
            statements = [HuntStatement(sql=sql) for sql in queries]
            specs[HUNT] = specs[HUNT].model_copy(update={"queries": statements})
        return HuntRunner(coord, worker, specs, failures=failures)

    def match(self, rows: int, ev: str = "logon") -> None:
        """Put *rows* records in the window of the hunt's next fire."""
        self.ch.command(
            f"INSERT INTO `{self.db}`.src "
            "SELECT {at:Int64}, {ev:String} FROM numbers({n:UInt64})",
            parameters={"at": self.fire - 10, "ev": ev, "n": rows},
        )

    def tick(self, runner: HuntRunner, at: int) -> None:
        self.now = at
        runner.tick(at)

    def run_fire(self, runner: HuntRunner, rows: int) -> None:
        """Match *rows* records, tick just after the fire that reads them, step to the next."""
        self.match(rows)
        self.tick(runner, self.fire + 1)
        self.fire += INTERVAL

    def runs(self) -> list[_Row]:
        """The run rows that carry an alert, the oldest fire first."""
        rows = self.ch.query(
            "SELECT status, rows_written, alert_status, alert_tries, alert_error, alert_owed "
            f"FROM `{self.db}`.hunt_run FINAL WHERE alert_status != '' ORDER BY fire"
        ).result_rows
        return [_Row(*row) for row in rows]

    def watermark(self) -> int | None:
        return self.coordinator("reader").get_watermark(HUNT)

    def next_try(self) -> int:
        """When the last of the waiting alerts is due."""
        return self._latest("next_try")

    def since(self) -> int:
        """When the last of the waiting alerts was written."""
        return self._latest("since")

    def _latest(self, field: str) -> int:
        return int(
            self.ch.query(
                "SELECT max(JSONExtractInt(alert_owed, {field:String})) "
                f"FROM `{self.db}`.hunt_run FINAL WHERE alert_status = 'waiting'",
                parameters={"field": field},
            ).result_rows[0][0]
        )

    def wakes_a_runner(self) -> bool:
        """Whether KEDA's query counts anything due."""
        return due_count(self.timed(self.ch), self.db) > 0

    def two_waiting(self, hook: Webhook) -> HuntRunner:
        """A runner whose last two fires *hook* answered 503, their alerts of 1 and 2 results."""
        hook.status = 503
        self.hunt(hook.url)
        runner = self.runner()
        self.run_fire(runner, rows=1)
        self.run_fire(runner, rows=2)
        return runner


@pytest.fixture
def lab(ch_client, dfe_db, tmp_path: Path) -> _Lab:
    return _Lab(ch_client, dfe_db, tmp_path)


def test_a_destination_down_for_two_fires_gets_each_alert_once_when_it_is_back(lab):
    with Webhook() as hook:
        hook.status = 503
        lab.hunt(hook.url)
        runner = lab.runner()
        lab.run_fire(runner, rows=1)
        lab.run_fire(runner, rows=2)

        first, second = lab.runs()
        assert (first.alert_status, first.tries) == ("waiting", 2)
        assert (second.alert_status, second.tries) == ("waiting", 1)
        assert re.fullmatch(r"hunt channel 1 \([0-9a-f]{8}\) answered 503", first.error)
        assert hook.bodies == []

        hook.status = 200
        back = lab.next_try()
        lab.tick(runner, back)
        lab.tick(runner, back + 3600)

    assert hook.detected == [1, 2]
    runs = lab.runs()
    assert [(r.status, r.rows_written) for r in runs] == [("completed", 1), ("completed", 2)]
    assert [(r.alert_status, r.tries, r.owed) for r in runs] == [("sent", 3, ""), ("sent", 2, "")]


def test_a_run_list_reads_each_fires_alert_from_its_row(lab):
    with Webhook() as hook:
        hook.status = 503
        lab.hunt(hook.url)
        runner = lab.runner()
        fire = lab.fire
        lab.run_fire(runner, rows=1)
        # The next fire is past the first try's wait, so its pass sends again.
        lab.run_fire(runner, rows=0)
        due = lab.next_try()
    # A rule's own miss of the first fire carries no alert columns.
    lab.ch.insert(
        f"{lab.db}.hunt_run",
        [[f"{HUNT}{RULE_MARK}r1", fire, "failed", 0]],
        column_names=["hunt_id", "fire", "status", "rows_written"],
    )

    (later, first), _ = read_rule_executions(lab.ch, lab.db, "r1", [HUNT], limit=10, offset=0)

    assert first.alert is not None
    (channel,) = first.alert.waiting_for
    assert re.fullmatch(r"hunt channel 1 \([0-9a-f]{8}\)", channel)
    assert first.status == "failed"
    assert first.alert == AlertState(
        state=AlertStatus.WAITING,
        tries=2,
        error=f"{channel} answered 503",
        waiting_for=(channel,),
        next_try_time=due,
    )
    assert later.alert is None


@pytest.mark.parametrize(
    ("enabled", "becomes", "want_status", "want_error"),
    [
        pytest.param(True, "kept", "sent", "", id="the_alert_arrives"),
        pytest.param(False, "kept", "sent", "", id="a_disabled_hunt_still_gets_it"),
        pytest.param(
            True, "deleted", "failed", "the hunt was deleted", id="a_deleted_hunts_is_dropped"
        ),
        pytest.param(
            True,
            "taken_off",
            "failed",
            "is no longer on the hunt",
            id="a_destination_taken_off_is_given_up",
        ),
    ],
)
def test_an_alert_outlives_the_runner_that_fired_it(lab, enabled, becomes, want_status, want_error):
    with Webhook() as hook:
        hook.status = 503
        lab.hunt(hook.url)
        lab.run_fire(lab.runner("w1"), rows=1)
        assert [r.alert_status for r in lab.runs()] == ["waiting"]

        hook.status = 200
        lab.hunt(*[hook.url] * (becomes != "taken_off"), enabled=enabled)
        if becomes == "deleted":
            (lab.hunt_dir / f"{HUNT}.yaml").unlink()
        lab.tick(lab.runner("w2"), lab.next_try())

    assert len(hook.bodies) == (want_status == "sent")
    (run,) = lab.runs()
    assert (run.alert_status, run.owed) == (want_status, "")
    if want_error:
        assert run.error.endswith(want_error)


@pytest.mark.parametrize("taken", [0, 1], ids=["before_the_first", "before_the_second"])
def test_a_runner_stopped_part_way_through_a_send_leaves_only_what_is_still_owed(lab, taken):
    with Webhook() as first, Webhook() as second:
        stops_at = [first.url, second.url][taken]

        def stops(config: AlertConfig) -> AlertDispatcher:
            if config.channels == [stops_at]:
                raise _Stopped
            return AlertDispatcher(config)

        lab.hunt(first.url, second.url)
        runner = lab.runner("w1", dispatcher=stops)
        with pytest.raises(_Stopped):
            lab.run_fire(runner, rows=1)
        assert [(r.alert_status, r.tries) for r in lab.runs()] == [("waiting", 1)]
        assert (first.asked, second.asked) == (taken, 0)

        lab.tick(lab.runner("w2"), lab.next_try())

    assert (len(first.bodies), len(second.bodies)) == (1, 1)
    assert [(r.alert_status, r.tries) for r in lab.runs()] == [("sent", 2)]


def test_a_destination_that_is_up_gets_it_once_while_another_is_down(lab):
    with Webhook() as up, Webhook() as down:
        down.status = 503
        lab.registry.add(AlertDestination(name="ops", url=up.url))
        lab.hunt(down.url, destinations=("ops",))
        runner = lab.runner()
        lab.run_fire(runner, rows=1)
        for _ in range(2):
            lab.tick(runner, lab.next_try())
        assert (up.asked, down.asked) == (1, 3)

        down.status = 200
        lab.tick(runner, lab.next_try())

    assert (up.asked, len(down.bodies)) == (1, 1)
    assert [(r.alert_status, r.tries) for r in lab.runs()] == [("sent", 4)]


@pytest.mark.parametrize("skew", [0, 7200, -7200], ids=["in_step", "fast", "slow"])
def test_an_alert_never_taken_is_shown_failed_after_the_limit_with_no_url(lab, skew):
    with Webhook() as hook:
        hook.status = 503
        lab.hunt(hook.url)
        runner = lab.runner(limit=600, skew=skew)
        lab.run_fire(runner, rows=1)
        since = lab.now
        tried = [0]
        while lab.runs()[0].alert_status == "waiting" and len(tried) < 10:
            lab.tick(runner, lab.next_try())
            tried.append(lab.now - since)
        lab.tick(runner, lab.now + 3600)

    assert tried == [0, 60, 180, 420, 600]
    assert hook.asked == 5
    (run,) = lab.runs()
    assert (run.alert_status, run.tries, run.owed) == ("failed", 5, "")
    assert re.fullmatch(r"hunt channel 1 \([0-9a-f]{8}\) answered 503", run.error)
    stored = str(lab.ch.query(f"SELECT * FROM `{lab.db}`.hunt_run").result_rows)
    assert hook.host not in stored
    assert "json://" not in stored


def test_a_retry_another_runner_has_claimed_is_left_to_it(lab):
    with Webhook() as hook:
        hook.status = 503
        lab.hunt(hook.url)
        runner = lab.runner()
        fire = lab.fire
        lab.run_fire(runner, rows=1)
        hook.status = 200

        lab.now = lab.next_try()
        other = lab.coordinator("other")
        assert other.try_claim(f"{HUNT}{ALERT_MARK}", fire)
        # A retry runs no query, so it takes no place under the cap on runs.
        assert other.active_count() == 0
        lab.tick(runner, lab.now)
        assert hook.asked == 1

        other.release(f"{HUNT}{ALERT_MARK}", fire)
        lab.tick(runner, lab.now)

    assert hook.asked == 2
    assert [r.alert_status for r in lab.runs()] == ["sent"]


def test_a_runner_stopped_before_the_watermark_leaves_its_alert_and_its_window(lab):
    with Webhook() as hook:
        lab.hunt(hook.url)
        stops = _FaultyClient(lab.ch, _WATERMARK, _Stopped())
        with pytest.raises(_Stopped):
            lab.run_fire(lab.runner("w1", ch=stops, queries=[lab.copies()]), rows=1)
        assert (hook.asked, lab.watermark()) == (0, None)

        lab.tick(lab.runner("w2", queries=[lab.copies()]), lab.next_try())

    assert hook.detected == [1]
    assert lab.watermark() == lab.fire
    # The second read found nothing new, and its row kept the first one's alert.
    assert [r[:4] for r in lab.runs()] == [("completed", 0, "sent", 2)]


@pytest.mark.parametrize(
    ("marker", "second", "want"),
    [
        pytest.param(_RUN, "", ("sent", 1), id="its_row_was_refused"),
        pytest.param(_WATERMARK, "", ("waiting", 1), id="its_watermark_was_refused"),
        pytest.param(
            None,
            "INSERT INTO tgt SELECT toString(throwIf(1)) FROM src WHERE {window}",
            ("sent", 1),
            id="its_second_statement_failed",
        ),
    ],
)
def test_a_failed_fire_holds_its_window_and_alerts_what_it_stored(lab, marker, second, want):
    queries = [lab.copies()]
    if second:
        queries.append(second.replace("tgt", f"`{lab.db}`.tgt").replace("src", f"`{lab.db}`.src"))
    refused = OperationalError("connection refused")
    with Webhook() as hook:
        lab.hunt(hook.url)
        ch = _FaultyClient(lab.ch, marker, refused) if marker else lab.ch
        runner = lab.runner(ch=ch, queries=queries)
        lab.run_fire(runner, rows=1)
        assert lab.watermark() is None
        assert [(r.status, (r.alert_status, r.tries)) for r in lab.runs()] == [("failed", want)]

        lab.tick(runner, lab.now + 3600)

    assert hook.detected == [1]
    assert [r.alert_status for r in lab.runs()] == ["sent"]


@pytest.mark.parametrize("run_now", [False, True], ids=["a_peers_record", "a_run_now"])
@pytest.mark.parametrize(("answers", "kept"), [(503, "waiting"), (200, "sent")])
def test_another_write_of_the_same_fire_keeps_its_alert(lab, run_now, answers, kept):
    reason = "" if run_now else "it's a \\ fault\tof\ntwo lines"
    with Webhook() as hook:
        hook.status = answers
        lab.hunt(hook.url)
        fire = lab.fire
        lab.run_fire(lab.runner(), rows=1)
        (before,) = lab.runs()
        assert before.alert_status == kept
        peer = lab.coordinator("peer")
        if run_now:
            peer.request_run(HUNT, fire)
        else:
            peer.record_run(HUNT, fire, 0, status="failed", error=reason)

    status = "requested" if run_now else "failed"
    assert lab.runs() == [before._replace(status=status, rows_written=0)]
    stored = lab.ch.query(f"SELECT error FROM `{lab.db}`.hunt_run FINAL WHERE fire = {fire}")
    assert stored.result_rows == [(reason,)]


@pytest.mark.parametrize(
    ("marker", "row"),
    [
        pytest.param(_ALERT, True, id="as_it_is_sent"),
        pytest.param(_RUN, False, id="before_its_row_is_written"),
    ],
)
def test_an_alert_goes_to_every_destination_with_clickhouse_gone(lab, marker, row):
    gone = _FaultyClient(lab.ch, marker, OperationalError("connection refused"), gone=True)
    with Webhook() as first, Webhook() as second:
        lab.hunt(first.url, second.url)
        lab.run_fire(lab.runner(ch=gone), rows=1)

    assert (first.detected, second.detected) == ([1], [1])
    assert [r.alert_status for r in lab.runs()] == ["waiting"] * row


@pytest.mark.parametrize("holds", ["a_later_try", "another_alert", "a_joined_message"])
def test_a_sender_that_lost_its_turn_stops_and_leaves_the_row_alone(lab, holds):
    other = lab.coordinator("other")
    fire = lab.fire
    taken: list[list[_Row]] = []
    with Webhook() as first, Webhook() as second:

        def loses(config: AlertConfig) -> AlertDispatcher:
            if config.channels == [first.url]:
                held, _ = other.waiting_alert(HUNT, fire)
                assert held is not None
                if holds == "a_later_try":
                    assert other.record_alert(HUNT, fire, held.started(lab.now, 3600))
                elif holds == "another_alert":
                    other.record_run(HUNT, fire, 1, alert=replace(held, since=held.since + 1))
                else:
                    other.record_run(HUNT, fire, 1, alert=held.joined(held))
                taken.append(lab.runs())
            return AlertDispatcher(config)

        lab.hunt(first.url, second.url)
        lab.run_fire(lab.runner(dispatcher=loses), rows=1)

    assert (first.asked, second.asked) == (1, 0)
    assert [lab.runs()] == taken


@pytest.mark.parametrize("skew", [0, 600], ids=["in_step", "fast"])
def test_a_rivals_dropped_claim_does_not_hide_the_runner_that_is_sending(lab, skew):
    with Webhook() as hook:
        hook.status = 503
        lab.hunt(hook.url)
        runner = lab.runner(skew=skew)
        fire = lab.fire
        lab.run_fire(runner, rows=1)
        hook.status = 200

        lab.now = lab.next_try()
        sender = lab.coordinator("sender")
        assert sender.try_claim(HUNT, fire)
        # A rival's claim that landed too late: its row is the latest and its marker has ended.
        lab.ch.insert(
            "hunt_lease",
            [[HUNT, "rival", fire, lab.now + 300], [f"{HUNT}#claim/rival", "rival", fire, 0]],
            column_names=["hunt_id", "owner", "fire", "lease_until"],
            database=lab.db,
        )
        latest = sender.current_lease(HUNT)
        assert latest is not None
        assert (latest.owner, latest.lease_until) == ("rival", 0)
        lab.tick(runner, lab.now)
        assert hook.asked == 1

        sender.release(HUNT, fire)
        lab.tick(runner, lab.now)

    assert hook.detected == [1]


@pytest.mark.parametrize("stored", [False, True], ids=["it_stored_nothing", "it_stored_matches"])
def test_an_auto_disable_alert_is_in_the_one_write_of_the_failed_fires_row(lab, stored):
    failures = HuntFailures(
        initial_seconds=0, max_seconds=0, jitter=lambda w: 0.0, autodisable_failures=1
    )
    queries = [lab.copies()] * stored + [lab.copies(" SETTINGS max_rows_to_read = 1")]
    with Webhook() as hook:
        lab.hunt(hook.url)
        # The stop is the next write after the row, so a second write of the row never happens.
        stops = _FaultyClient(lab.ch, _STOP, _Stopped())
        with pytest.raises(_Stopped):
            lab.run_fire(lab.runner(ch=stops, failures=failures, queries=queries), rows=2)
        (run,) = lab.runs()
        assert (run.status, run.alert_status, run.tries) == ("failed", "waiting", 0)

        lab.tick(lab.runner("w2", queries=queries), lab.now)

    assert [body["title"] for body in hook.bodies] == [f"DFE hunt {HUNT} auto-disabled"]
    assert hook.detected == [2] * stored
    assert [(r.status, r.alert_status) for r in lab.runs()] == [("failed", "sent")]


@pytest.mark.parametrize(
    ("status", "past_limit", "tries", "want_asked", "want"),
    [
        pytest.param(503, False, 1, 1, "waiting", id="a_5xx_is_down"),
        pytest.param(429, False, 1, 1, "waiting", id="a_429_is_down"),
        pytest.param(400, False, 1, 3, "waiting", id="a_message_turned_away_is_not"),
        pytest.param(503, True, 1, 1, "failed", id="down_past_the_limit"),
        pytest.param(503, True, 0, 2, "failed", id="never_tried_and_past_the_limit"),
        pytest.param(400, True, 1, 3, "failed", id="turned_away_past_the_limit"),
        pytest.param(200, True, 1, 3, "sent", id="the_last_try_past_the_limit_arrives"),
    ],
)
def test_a_destination_found_down_is_sent_nothing_more_that_tick(
    lab, status, past_limit, tries, want_asked, want
):
    with Webhook() as hook:
        runner = lab.two_waiting(hook)
        coord = lab.coordinator("w1")
        # Another hunt's alert to the same destination, which this runner has no spec for.
        lab.hunt(hook.url, name="other")
        waiting, _ = coord.waiting_alert(HUNT, lab.fire - INTERVAL)
        assert waiting is not None
        coord.record_run("other", lab.fire, 1, alert=waiting)
        coord.record_run(HUNT, lab.fire - INTERVAL, 2, alert=replace(waiting, tries=tries))
        before, asked = lab.runs(), hook.asked

        hook.status = status
        lab.now = lab.next_try() + 2 * ALERT_RETRY_SECONDS * past_limit
        # No fire is due, so only the alerts can wake a runner.
        coord.set_watermark(HUNT, lab.now)
        assert lab.wakes_a_runner()
        lab.tick(runner, lab.now)

        after = lab.runs()
        assert hook.asked - asked == want_asked
        assert [r.alert_status for r in after[:2]] == [want] * 2
        unsent = [r for r, was in zip(after[:2], before[:2], strict=True) if r.tries == was.tries]
        assert len(unsent) == max(2 - want_asked, 0)
        assert all(r.error.endswith("just before, so this was not sent") for r in unsent)

        # The other hunt is left to a later tick where the destination was found down.
        left = want_asked < 3
        assert (after[2] == before[2]) is left
        assert (coord.current_lease(f"other{ALERT_MARK}") is None) is left
        assert lab.wakes_a_runner() is left
        if left:
            lab.tick(runner, lab.now)
            after, want_asked = lab.runs(), want_asked + 1
            assert hook.asked - asked == want_asked
        assert [r.alert_status for r in after] == [want] * 3

        assert not lab.wakes_a_runner()
        lab.tick(runner, lab.now)
        assert (lab.runs(), hook.asked - asked) == (after, want_asked)


@pytest.mark.parametrize("hunt_id", [HUNT, "other"], ids=["the_same_hunts", "another_hunts"])
def test_a_slow_destination_leaves_the_rest_to_the_next_tick(lab, hunt_id):
    clock = [0.0]

    def slow(config: AlertConfig) -> AlertDispatcher:
        clock[0] += 31
        return AlertDispatcher(config)

    with Webhook() as hook:
        coord = lab.coordinator("w1")
        for name in {HUNT, hunt_id}:
            lab.hunt(hook.url, name=name)
        alert = MatchNotifier().compose(load_specs(lab.hunt_dir)[HUNT], 1, None, lab.now)
        assert alert is not None
        coord.record_run(HUNT, 1, 1, alert=alert)
        coord.record_run(hunt_id, 2, 1, alert=replace(alert, since=alert.since + 1))
        alerts = RunAlerts(
            coord,
            MatchNotifier(dispatcher_factory=slow),
            HuntRunnerMetrics(),
            limit_seconds=ALERT_RETRY_SECONDS,
            alerts_of=partial(hunt_alerts, lab.hunt_dir),
            monotonic=lambda: clock[0],
        )

        alerts.retry()
        assert [r.alert_status for r in lab.runs()] == ["sent", "waiting"]
        assert coord.current_lease(f"other{ALERT_MARK}") is None
        alerts.retry()

    assert [r.alert_status for r in lab.runs()] == ["sent", "sent"]
    assert hook.asked == 2


@pytest.mark.parametrize("past_limit", [False, True], ids=["within_the_limit", "past_the_limit"])
def test_a_destination_a_tick_had_no_time_for_goes_first_at_the_next_try(lab, past_limit):
    clock = [0.0]

    def slow(config: AlertConfig) -> AlertDispatcher:
        clock[0] += 31
        return AlertDispatcher(config)

    with Webhook() as down, Webhook() as up:
        down.status = 503
        lab.hunt(down.url, up.url)
        coord = lab.coordinator("w1")
        alert = MatchNotifier().compose(load_specs(lab.hunt_dir)[HUNT], 1, None, lab.now)
        assert alert is not None
        first, second = alert.owed
        coord.record_run(HUNT, 1, 1, alert=alert)
        alerts = RunAlerts(
            coord,
            MatchNotifier(dispatcher_factory=slow),
            HuntRunnerMetrics(),
            limit_seconds=600,
            alerts_of=partial(hunt_alerts, lab.hunt_dir),
            monotonic=lambda: clock[0],
        )
        lab.now += 600 * past_limit

        alerts.retry()
        (run,) = lab.runs()
        assert (down.asked, up.asked, run.alert_status) == (1, 0, "waiting")
        assert json.loads(run.owed)["owed"] == ([second] if past_limit else [second, first])

        lab.now = max(lab.now, lab.next_try())
        alerts.retry()
        (run,) = lab.runs()

    assert (down.asked, up.asked) == (1, 1)
    assert run.alert_status == ("failed" if past_limit else "waiting")
    assert run.error == f"{first} answered 503"


def test_an_alert_another_sender_took_up_ends_alone(lab):
    with Webhook() as hook:
        lab.two_waiting(hook)
        hook.status = 200
        first = lab.fire - 2 * INTERVAL
        other = lab.coordinator("other")
        taken: list[bool] = []

        def loses(config: AlertConfig) -> AlertDispatcher:
            if not taken:
                held, _ = other.waiting_alert(HUNT, first)
                assert held is not None
                taken.append(other.record_alert(HUNT, first, held.started(lab.now, 3600)))
            return AlertDispatcher(config)

        lab.tick(lab.runner("w2", dispatcher=loses), lab.next_try())

    assert taken == [True]
    assert hook.detected == [1, 2]
    assert [r.alert_status for r in lab.runs()] == ["waiting", "sent"]


@pytest.mark.parametrize(
    ("then", "want_status"),
    [
        pytest.param("succeeds", "completed", id="it_succeeds"),
        pytest.param("fails", "failed", id="it_fails_again"),
        pytest.param("is_stopped", "failed", id="the_runner_stops_the_hunt"),
    ],
)
def test_a_fire_run_again_joins_its_matches_to_the_message_still_waiting(lab, then, want_status):
    stopped = then == "is_stopped"
    second = {
        "succeeds": [],
        "fails": [lab.fails()],
        "is_stopped": [lab.copies(" SETTINGS max_rows_to_read = 1")],
    }
    failures = HuntFailures(
        initial_seconds=0, max_seconds=0, jitter=lambda w: 0.0, autodisable_failures=int(stopped)
    )
    with Webhook() as down, Webhook() as up:
        down.status = 503
        lab.hunt(down.url)
        lab.match(1, "first")
        lab.tick(lab.runner(queries=[lab.copies(), lab.fails()]), lab.fire + 1)
        since = lab.since()

        lab.match(2, "second")
        lab.hunt(down.url, up.url)
        runner = lab.runner("w2", queries=[lab.copies(), *second[then]], failures=failures)
        lab.tick(runner, lab.fire + 2)
        assert [r.alert_status for r in lab.runs()] == ["waiting"]
        assert lab.since() == since

        down.status = 200
        lab.tick(runner, lab.next_try())

    for hook in (down, up):
        assert hook.detected == [1, 2]
        (body,) = hook.bodies
        assert ("auto-disabled" in body["title"]) is stopped
        assert ("The hunt runner stopped" in body["message"]) is stopped
    assert [(r.status, r.alert_status) for r in lab.runs()] == [(want_status, "sent")]


@pytest.mark.parametrize(
    ("again", "ends", "want"),
    [
        pytest.param("succeeds", True, [2], id="it_succeeds"),
        pytest.param("fails", True, [2], id="it_fails_again"),
        pytest.param("succeeds", False, [1, 2], id="the_sender_outlasts_a_lease"),
    ],
)
def test_a_fire_run_again_waits_for_a_peer_sending_its_alert(lab, again, ends, want):
    fire, peer = lab.fire, lab.coordinator("peer")
    key = f"{HUNT}{ALERT_MARK}"
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if ends and len(waits) == 3:
            sending, _ = peer.waiting_alert(HUNT, fire)
            assert sending is not None
            assert peer.record_alert(HUNT, fire, sending.ended({}, lab.now, 3600))
            peer.release(key, fire)

    with Webhook() as hook:
        lab.hunt(hook.url)
        lab.match(1, "first")
        first = lab.runner(queries=[lab.copies(), lab.fails()])
        assert peer.try_claim(key, fire)
        lab.tick(first, fire + 1)
        assert (hook.asked, [r.alert_status for r in lab.runs()]) == (0, ["waiting"])

        lab.match(2, "second")
        second = [lab.copies(), *[lab.fails()] * (again == "fails")]
        ch = _Renewals(lab.ch)
        lab.tick(lab.runner("w2", queries=second, ch=ch, sleep=sleep), fire + 2)

    assert [f"hunt-lease-{key}" in names for names in ch.seen] == [ends]
    assert hook.detected == want
    assert [r.alert_status for r in lab.runs()] == ["sent"]
    assert sum(waits) == 3 if ends else sum(waits) > peer.lease_seconds
