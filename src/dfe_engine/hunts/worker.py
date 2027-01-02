#  Project:      dfe-engine
#  File:         hunts/worker.py
#  Purpose:      Hunt worker execution - windowed query + crash-safe checkpoint
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Execute one hunt run against ClickHouse, incrementally + crash-safe.

Each of a hunt's statements carries a ``{window}`` placeholder. The worker
substitutes the incremental predicate on the hunt's timestamp field, runs them (each
INSERTs matched rows into its target table), then advances the watermark ONLY after
they commit - so a crashed pod re-runs the same window from the last committed
watermark (no gap, no loss). The watermark lives in ClickHouse via the
ChCoordinator (survivable, independent of the engine).

A hunt with nothing to run RAISES. Advancing the watermark past a window nothing
scanned is a clean-looking success that detects nothing and leaves no evidence.

The INSERT's row count is recorded with the fire it belongs to. ClickHouse is the
only thing that knows how many rows a hunt wrote, and until now the worker read
that number and threw it away, so the API could not say whether a hunt found
anything.

A statement compiled from a rule carries a LIMIT, the per-run detection cap. When
it writes that many rows the worker counts every match in the window and, if the
count is over the cap, writes one summary row carrying it, logs a WARN and bumps
the capped and dropped counters. The watermark still advances and the run is still
``completed``: holding the window would re-run the same flood on every fire.

Two layers keep a late row from being skipped. The safe horizon holds a due hunt
while the replica answering is behind on its tables, for at most a deferral cap
counted from the first poll it held. A fire the cap lets run short of the horizon
records that horizon, and the next fire re-reads from it. Each compiled rule also
re-reads an overlap before its watermark and leaves out every source row it has
already detected, keyed on (hunt, rule, matched ``_uuid``). A row is never
missed when it becomes readable within the overlap plus the deferral cap. Anything
later is, and ``hunt_safe_horizon_cap_reached_total`` and
``hunt_safe_horizon_seconds_behind`` show the lag that reaches past that bound. The
dedupe reads the answering replica's detections, so a fire the cap lets run while
that replica's detection table lags can write and notify a duplicate, which
``hunt_safe_horizon_cap_ran_with_target_lag_total`` counts.

Sigma rules share statements (:mod:`~dfe_engine.hunts.rule_batches`). One at fault misses
the window rather than holding it, and the miss is on record before the watermark moves. A
fault of the server's, a detection that wasn't stored or a miss that can't be recorded
fails the fire.
"""

import json
import math
import time
from collections import Counter
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from clickhouse_connect.driver.exceptions import ClickHouseError
from scalo.logger import logger

from dfe_engine.clickhouse.attribution import DfeQueryTags
from dfe_engine.clickhouse.errors import (
    caller_message,
)
from dfe_engine.clickhouse.inserts import written_rows
from dfe_engine.clickhouse.quoting import quote_identifier, quote_literal
from dfe_engine.hunts.alert_resend import AlertsOf, RunAlerts
from dfe_engine.hunts.ch_coordinator import ALERT_MARK, ChCoordinator
from dfe_engine.hunts.checkpoint import DETECTION_TIME_COLUMNS, predicate, read_from, window
from dfe_engine.hunts.delivery import MatchNotifier
from dfe_engine.hunts.execution_cost import measure_hunt_cost
from dfe_engine.hunts.hunt_output import HuntResultSchema
from dfe_engine.hunts.hunt_spec import HuntSpec, HuntStatement
from dfe_engine.hunts.org_fence import rule_settings
from dfe_engine.hunts.rule_batches import (
    READ_LIMITS,
    REJOIN_SECONDS,
    Calls,
    Event,
    Found,
    HuntFaultError,
    Miss,
    Part,
    PartQueue,
    Rest,
    RuleGroup,
    detections,
    failing_seconds,
    fault_message,
    fewer_may_run,
    statement_seconds,
    tried_alone,
    window_parameters,
)
from dfe_engine.hunts.rule_compiler import (
    MATCHED,
    NIL_UUID,
    SUMMARY,
    UNSEEN_TOKEN,
    summary_sql,
)
from dfe_engine.hunts.run_alert import RunAlert
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics
from dfe_engine.hunts.safe_horizon import DEFERRED_SINCE, SAFE_FROM, read_safe_horizon
from dfe_engine.settings import (
    ALERT_RETRY_SECONDS,
    SAFE_HORIZON_COMMIT_ALLOWANCE_SECONDS,
    SAFE_HORIZON_MAX_DEFERRAL_SECONDS,
    WINDOW_OVERLAP_SECONDS,
    DetectionGuardSettings,
)

if TYPE_CHECKING:
    from dfe_engine.hunts.runner import HuntFailures

WINDOW_TOKEN = "{window}"  # noqa: S105, RUF100 - a SQL template placeholder

UNTOLD = "untold"
"""The hunt's mark while detections may be stored that no alert covers.

It holds when the first of them may have been stored, in the server's epoch milliseconds.
"""

_ALERT_POLL_SECONDS = 1.0
"""Seconds between tries for the claim on a hunt's alerts."""


class EmptyHuntQuery(RuntimeError):
    """A hunt that compiled to no statements, so there is nothing to execute."""


class NoHuntCustomers(EmptyHuntQuery):
    """A rules hunt naming no customer, so it may read no org and runs nothing."""


class UnknownHuntCustomers(EmptyHuntQuery):
    """A rules hunt holding a customer the engine stored no tenant ids for, so it runs nothing."""


def _skipped(spec: HuntSpec) -> str:
    """Each rule the hunt did not run, for the fire's record, or empty."""
    refused = [
        f"the runner refused rule {name}: save it again to see why, or read the runner's log"
        for name in spec.refused_rules
    ]
    skipped = [
        f"rule {name} did not run: {reason}" for name, reason in sorted(spec.skipped_rules.items())
    ]
    return "; ".join(refused + skipped)


def query_settings(hunt_id: str, fire: int | None = None, workload: str = "") -> dict[str, str]:
    """Per-query ClickHouse settings that attribute (and optionally class) a hunt run.

    ``log_comment`` is a JSON :class:`DfeQueryTags` payload (feature=hunts, id=the
    hunt) so ``system.query_log`` -> the ``query_log_archive`` MV KEEPS the row (the
    MV drops non-JSON log_comments) and the cost leaderboard attributes cost back to
    the hunt. The ``run`` tag (the fire's scheduled start) lets the smoothing cost model
    group a fire's statements. ``workload`` puts the query in a CH WORKLOAD for server-side
    fair-share, but is only set when a workload name is CONFIGURED: setting an
    UNDEFINED workload errors on the server, and the "hunts" workload is not
    provisioned until the smoothing backstop lands
    (docs/data-plane/hunt-schedule-smoothing.md), so it defaults OFF. Pure, so it is
    unit-testable. The real attribution is verified in the live-CH Phase A test.
    """
    tags = DfeQueryTags(
        feature="hunts",
        kind="hunt",
        id=hunt_id,
        run=str(fire) if fire is not None else None,
    )
    settings = {"log_comment": tags.to_json()}
    if workload:
        settings["workload"] = workload
    return settings


def _quoted(table: tuple[str, str]) -> str:
    return f"{quote_identifier(table[0])}.{quote_identifier(table[1])}"


def _safe_horizon_tables(spec: HuntSpec) -> list[tuple[str, str]]:
    """The tables a fire reads or writes, whose replicas the safe horizon checks."""
    tables: set[tuple[str, str]] = set()
    for statement in spec.queries:
        tables.update(t for t in (statement.source, statement.target) if t is not None)
    for group in spec.batches:
        tables.update((group.source, group.target))
    return sorted(tables)


def _rested_for(part: Part, parts: Iterable[Part]) -> tuple[str, ...]:
    """The orgs a rest of the part's rule is kept by, none where it lacks just those set apart."""
    source = part.group.source
    apart = {o for each in parts if each.apart and each.group.source == source for o in each.orgs}
    return part.orgs if set(part.group.tenant_ids) - apart - set(part.orgs) else ()


@dataclass(slots=True)
class _Kept:
    """A hunt's Sigma rules in the parts its last fire ended with.

    Attributes:
        groups: The groups the parts were cut from.
        parts: The parts, those the last fire didn't reach first.
        refused: Why each rule no part has can't run.
        cut: The rules of each part cut up since the last fire that finished.
        join_at: The first fire to write them whole again.
        owed: Seconds the parts set apart have run past what the hunt has for them.
    """

    groups: list[RuleGroup]
    parts: list[Part] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    cut: list[tuple[str, ...]] = field(default_factory=list)
    join_at: int | None = None
    owed: float = 0.0


@dataclass(slots=True)
class _Turn:
    """What one fire runs of a hunt's parts.

    Attributes:
        kept: The hunt's parts, which the fire updates.
        parts: Those to run.
        back: Those of a rule back from its rest, the longest rested first.
        idle: Those of a rule still at rest.
        apart: Those set apart, the longest untried first.
        reasons: Why each rule of *back* and *idle* is a miss if it isn't tried, by its id.
    """

    kept: _Kept
    parts: list[Part] = field(default_factory=list)
    back: list[Part] = field(default_factory=list)
    idle: list[Part] = field(default_factory=list)
    apart: list[Part] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _Stored:
    """What one try of a fire has newly stored, which is what it alerts if it fails.

    Attributes:
        rows: Rows written, none of them by an earlier try.
        matched: How many records each rule matched.
        refused: How many of each rule's matches the results table refused.
        refusals: The summary rows that say so.
        on_row: Whether the fire's run row holds its alert.
        untold: Whether a write that wasn't confirmed, or an earlier try, may have stored
            detections no alert covers.
        since: What the hunt's :data:`UNTOLD` mark holds or will.
        marked: Whether the hunt has that mark.
        unsure: Whether a write began and wasn't confirmed.
    """

    rows: int = 0
    matched: Counter[str] = field(default_factory=Counter)
    refused: Counter[str] = field(default_factory=Counter)
    refusals: int = 0
    on_row: bool = False
    untold: bool = False
    since: int = 0
    marked: bool = False
    unsure: bool = False

    @property
    def told(self) -> tuple[int, Counter[str]]:
        """The rows and each rule's matches an alert of this try names."""
        return self.rows + self.refusals, self.matched + self.refused

    def add(self, rule_id: str, rows: int, matches: int) -> None:
        self.rows += rows
        if rule_id and matches:
            self.matched[rule_id] += matches

    def add_chunk(self, chunk: Iterable[tuple[Found, Event]]) -> None:
        """Count confirmed detections, and with a rule's last what its cap left out."""
        for one, event in chunk:
            left_out = one.matches - len(one.first) if event is one.first[-1] else 0
            self.add(one.rule.rule_id, 1, 1 + left_out)


class HuntWorker:
    """Runs a hunt's windowed query and advances its watermark on success."""

    def __init__(
        self,
        ch: Any,
        coordinator: ChCoordinator,
        workload: str = "",
        metrics: HuntRunnerMetrics | None = None,
        notifier: MatchNotifier | None = None,
        *,
        overlap_seconds: int = WINDOW_OVERLAP_SECONDS,
        safe_horizon: bool = True,
        max_deferral_seconds: int = SAFE_HORIZON_MAX_DEFERRAL_SECONDS,
        commit_allowance_seconds: int = SAFE_HORIZON_COMMIT_ALLOWANCE_SECONDS,
        clock: Callable[[], float] = time.time,
        guard: DetectionGuardSettings | None = None,
        failures: HuntFailures | None = None,
        max_memory: int = 0,
        alert_retry_seconds: int = ALERT_RETRY_SECONDS,
        alerts_of: AlertsOf = lambda _hunt_id: {},
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._ch = ch
        self._sleep = sleep
        # Times a hold when the server's own clock could not be read with the horizon.
        self._clock = clock
        self._overlap = overlap_seconds
        self._safe_horizon = safe_horizon
        self._max_deferral = max_deferral_seconds
        self._commit_allowance = commit_allowance_seconds
        # Polls each hunt has been held for, for the per-fire count.
        self._deferrals: dict[str, int] = {}
        # The fire each hunt was last let go for, and where the cap left it short: the
        # horizon, or the window's own start when the horizon could not be read.
        self._released: dict[str, tuple[int, int | None, bool]] = {}
        self._coord = coordinator
        # Optional CH WORKLOAD name for server-side fair-share. Empty = do not set it
        # (an undefined workload errors). Provisioned later (the v2 smoothing backstop).
        self._workload = workload
        # No manager wired records nothing, which is what the unit suite runs on.
        self._metrics = metrics or HuntRunnerMetrics()
        # None sends nothing: the unit suite and a runner with no destinations configured.
        self._alerts = (
            RunAlerts(
                coordinator,
                notifier,
                self._metrics,
                limit_seconds=alert_retry_seconds,
                alerts_of=alerts_of,
            )
            if notifier is not None
            else None
        )
        # None leaves the fire's cost unmeasured. The runner passes the detection guard
        # only with hunts.measure_fire_cost on, because the preview runs inside the lease.
        self._guard = guard
        # Each hunt's last fire whose row and watermark were both written, so a later
        # failure is not recorded over the completed fire.
        self._recorded: dict[str, int] = {}
        self._stored: dict[str, _Stored] = {}
        # Hunts whose last failed try has an alert covering all it stored.
        self._covered: set[str] = set()
        # None tries a Sigma rule that missed again on every fire.
        self._failures = failures
        self._memory = {"max_memory_usage": str(max_memory)} if max_memory else {}
        self._parts: dict[str, _Kept] = {}

    def retain(self, hunt_ids: Collection[str]) -> None:
        """Forget every hunt not in *hunt_ids*."""
        for hunt_id in self._recorded.keys() - set(hunt_ids):
            self._metrics.rules_missed(hunt_id, 0)
        for kept in (self._parts, self._recorded, self._released, self._deferrals):
            for hunt_id in kept.keys() - set(hunt_ids):
                del kept[hunt_id]

    def fire_recorded(self, hunt_id: str, fire: int) -> bool:
        """Whether this worker finished the hunt's latest fire, *fire*, watermark and all."""
        return self._recorded.get(hunt_id) == fire

    def _execution_cost(self, spec: HuntSpec, batched_per_minute: float) -> tuple[int, str]:
        """The fire's cost window and estimate JSON, or zeros when it is not measured."""
        guard = self._guard
        if guard is None:
            return 0, ""
        try:
            return measure_hunt_cost(self._ch, spec, guard, batched_per_minute)
        except Exception as exc:
            logger.warning(
                "hunt cost estimate did not finish", hunt_id=spec.hunt_id, error=str(exc)
            )
            return guard.preview_window_minutes, ""

    def hold_for_safe_horizon(self, spec: HuntSpec, fire: int) -> bool:
        """Whether *fire* waits for the safe horizon this poll rather than running now.

        Checked before the claim, so a held fire costs one small read and no lease.
        A fire is held while the horizon is short of it, until the hunt has been held
        for ``max_deferral_seconds``, cut to its interval, counted from the first poll
        it was held across every fire since. Past that it runs, and the next fire
        re-reads from the horizon it ran short of. A horizon that cannot be read counts
        as unknown lag: the fire is held the same way, timed on the local clock, and
        one the cap lets run leaves the next fire re-reading its whole window.

        Args:
            spec: The hunt that is due.
            fire: The fire it is due for.

        Returns:
            True when the fire is held this poll.
        """
        tables = _safe_horizon_tables(spec)
        if not self._safe_horizon or not tables:
            return False
        hunt = spec.hunt_id
        began = time.monotonic()
        reading = None
        try:
            reading = read_safe_horizon(
                self._ch,
                tables,
                commit_allowance_seconds=self._commit_allowance,
                targets={s.target for s in spec.queries if s.target is not None}
                | {group.target for group in spec.batches},
            )
        except ClickHouseError as exc:
            logger.warning(
                "hunt safe horizon unreadable, so the fire is held as if the replica lagged",
                hunt_id=hunt,
                fire=fire,
                error=str(exc),
            )
            self._metrics.safe_horizon_unreadable(hunt)
        finally:
            self._metrics.safe_horizon_read(time.monotonic() - began)
        if reading is not None:
            behind = reading.seconds_behind(fire)
            self._metrics.safe_horizon_checked(hunt, behind)
            if behind == 0:
                self._release(hunt, fire, short_of=None)
                return False
        now = reading.now if reading is not None else int(self._clock())
        since = self._coord.get_safe_horizon_mark(hunt, DEFERRED_SINCE)
        if since is None:
            since = now
            self._coord.set_safe_horizon_mark(hunt, DEFERRED_SINCE, since)
        cap = min(self._max_deferral, spec.interval_seconds)
        if now - since < cap:
            self._deferrals[hunt] = self._deferrals.get(hunt, 0) + 1
            self._metrics.safe_horizon_deferred(hunt)
            return True
        logger.warning(
            "hunt fire held for its deferral cap runs short of the safe horizon, so the next "
            "fire re-reads from that horizon",
            hunt_id=hunt,
            fire=fire,
            safe_horizon_seconds_behind=None if reading is None else reading.seconds_behind(fire),
            deferral_cap_seconds=cap,
            held_seconds=now - since,
        )
        if reading is None:
            self._release(hunt, fire, short_of=None, unreadable=True)
            return False
        if reading.target_delay_seconds > 0:
            # The dedupe reads this replica's detections, so a lagging copy can let a duplicate through.
            self._metrics.safe_horizon_cap_ran_with_target_lag(hunt)
        self._release(hunt, fire, short_of=reading.horizon)
        return False

    def _release(
        self, hunt: str, fire: int, *, short_of: int | None, unreadable: bool = False
    ) -> None:
        """Record a fire let run, how many polls it waited, and where the cap left it short."""
        deferrals = self._deferrals.pop(hunt, 0)
        capped = short_of is not None or unreadable
        self._metrics.safe_horizon_released(hunt, deferrals=deferrals, capped=capped)
        self._released[hunt] = (fire, short_of, unreadable)

    @staticmethod
    def _seen(spec: HuntSpec, rule_ids: Collection[str], start: int, end: int) -> str:
        """The filter selecting these rules' detections over [start, end)."""
        field = spec.timestamp_field
        bound = predicate(start, end, field) if field in DETECTION_TIME_COLUMNS else "1"
        return (
            f"hunt_name = {quote_literal(spec.hunt_id)} "
            f"AND rule_id IN ({', '.join(map(quote_literal, rule_ids))}) AND {bound}"
        )

    def _unseen(
        self,
        spec: HuntSpec,
        statement: HuntStatement,
        start: int,
        end: int,
        *,
        before_ms: int | None = None,
    ) -> str:
        """The conjunct leaving out the source rows this rule already detected in the window.

        With *before_ms*, only detections inserted before that server time count, so a
        count run after the insert still sees the rows the insert wrote.
        """
        if statement.target is None:
            return ""
        seen = self._seen(spec, [statement.rule_id], start, end)
        if before_ms is not None:
            seen += f" AND UUIDv7ToDateTime(_uuid) < fromUnixTimestamp64Milli({int(before_ms)})"
        row = f"{statement.row}." if statement.row else ""
        return (
            f"({row}_org_id, {row}_uuid) NOT IN (SELECT _org_id, matched_uuid "  # noqa: S608 - quoted target, literals
            f"FROM {_quoted(statement.target)} WHERE {seen})"
        )

    def _overlap_read(
        self,
        spec: HuntSpec,
        source: tuple[str, str] | None,
        target: tuple[str, str] | None,
        rule_ids: Collection[str],
        window_start: int,
        read_start: int,
        end: int,
        settings: dict[str, str],
    ) -> None:
        """Count the overlap's re-read rows and the detections it skips. Only with metrics wired."""
        if not self._metrics.enabled or target is None or source is None:
            return
        reread = "0"
        if read_start < window_start:
            overlap = predicate(read_start, window_start, spec.timestamp_field)
            reread = f"(SELECT count() FROM {_quoted(source)} WHERE {overlap})"  # noqa: S608 - quoted source
        seen = self._seen(spec, rule_ids, read_start, end)
        skipped = f"(SELECT count() FROM {_quoted(target)} WHERE {seen})"  # noqa: S608 - quoted target, literals
        try:
            row = self._ch.query(f"SELECT {reread}, {skipped}", settings=settings).result_rows[0]
        except ClickHouseError as exc:
            logger.warning("hunt overlap count failed", hunt_id=spec.hunt_id, error=str(exc))
            return
        self._metrics.overlap_reread(spec.hunt_id, rows=int(row[0]), duplicates=int(row[1]))

    def _detection_latency(
        self,
        spec: HuntSpec,
        statement: HuntStatement,
        since_ms: int,
        read_start: int,
        end: int,
        settings: dict[str, str],
    ) -> None:
        """Record each detection the statement just wrote: its insert time less its row's load."""
        if statement.target is None:
            return
        seen = self._seen(spec, [statement.rule_id], read_start, end)
        try:
            rows = self._ch.query(
                "SELECT dateDiff('millisecond', _timestamp_load, UUIDv7ToDateTime(_uuid)) / 1000.0 "  # noqa: S608 - quoted target, literals
                f"FROM {_quoted(statement.target)} WHERE {seen} "
                f"AND matched_uuid != toUUID({quote_literal(NIL_UUID)}) "
                f"AND UUIDv7ToDateTime(_uuid) >= fromUnixTimestamp64Milli({int(since_ms)})",
                settings=settings,
            ).result_rows
        except ClickHouseError as exc:
            logger.warning(
                "hunt detection latency read failed", hunt_id=spec.hunt_id, error=str(exc)
            )
            return
        self._metrics.detection_latency(spec.hunt_id, [float(r[0]) for r in rows])

    def _clear_safe_horizon(self, hunt: str, *, safe_from: bool) -> None:
        """Clear a hunt's hold, and with *safe_from* the point its next fire re-reads from.

        The fire is committed, so a failure is logged. A mark left set has the next fire
        read further back, or not wait for the horizon, and that fire clears it.
        """
        try:
            if safe_from:
                self._coord.set_safe_horizon_mark(hunt, SAFE_FROM, 0)
            if self._coord.get_safe_horizon_mark(hunt, DEFERRED_SINCE) is not None:
                self._coord.set_safe_horizon_mark(hunt, DEFERRED_SINCE, 0)
        except ClickHouseError as exc:
            logger.warning("hunt safe horizon mark not cleared", hunt_id=hunt, error=str(exc))

    def _parts_of(self, spec: HuntSpec, fire: int) -> _Turn:
        """What this fire has to run.

        The parts the last fire ended with are used again, so a rule at fault is cut out
        once. They are written whole again when :meth:`_join_after` says.
        """
        failures = self._failures

        def rest_of(group: RuleGroup, rule_id: str, orgs: tuple[str, ...] = ()) -> Rest | None:
            if failures is None:
                return None
            return failures.rule_rest(spec.hunt_id, group.rules[rule_id], orgs)

        kept = self._parts.get(spec.hunt_id)
        if (
            kept is None
            or kept.groups != spec.batches
            or (kept.join_at is not None and fire >= kept.join_at)
        ):
            kept = _Kept(spec.batches)
            for group in spec.batches:
                alone = [[rule_id] for rule_id in group.rules if rest_of(group, rule_id)]
                together = [rule_id for rule_id in group.rules if not rest_of(group, rule_id)]
                for rule_ids in filter(None, (together, *alone)):
                    parts, refused = group.parts(rule_ids)
                    kept.parts += parts
                    kept.refused |= refused
            self._parts[spec.hunt_id] = kept
        # A rule that missed is the only one of its part.
        rests = [
            (
                part,
                rest_of(part.group, part.rule_ids[0], _rested_for(part, kept.parts))
                if len(part.rule_ids) == 1
                else None,
            )
            for part in kept.parts
            if not part.apart
        ]
        # Where every rule rests each is tried, once for this fire however often it starts.
        every = all(rest and rest.covers(fire) for _part, rest in rests)
        turn = _Turn(kept, apart=[part for part in kept.parts if part.apart])
        for part, rest in sorted(rests, key=lambda at: at[1].fire if at[1] else 0):
            if rest is None:
                turn.parts.append(part)
                continue
            tried = rest.fire == fire
            idle = tried or (rest.covers(fire) and not every)
            (turn.idle if idle else turn.back).append(part)
            turn.reasons[part.rule_ids[0]] = rest.said_at(fire)
        return turn

    def _run_batches(
        self,
        spec: HuntSpec,
        fire: int,
        *,
        start: int,
        read_start: int,
        end: int,
        seconds: int,
        settings: dict[str, str],
        began_ms: int,
        stored: _Stored,
    ) -> tuple[int, dict[str, str], set[str], dict[str, int]]:
        """Run the hunt's Sigma rules over ``[read_start, end)``, adding to *stored* as they do.

        Returns:
            The rows written, why each rule that missed did, those that ran for some of
            their orgs, and how much each rule matched.

        Raises:
            HuntFaultError: The fault isn't the rules', so the window is held.
        """
        window = window_parameters(read_start, end, start)
        limited = (
            settings
            | rule_settings(spec.tenant_ids)
            | {"max_execution_time": str(seconds)}
            | self._memory
        )
        columns = HuntResultSchema().insert_columns()
        began = time.monotonic()
        written = 0
        matched: dict[str, int] = {}
        # The part's events already counted, since a write tried again sends them again.
        counted: set[int] = set()
        for group in spec.batches:
            self._overlap_read(
                spec, group.source, group.target, group.rules, start, read_start, end, limited
            )

        def probe(part: Part) -> None:
            self._ch.query(part.group.probe_sql, parameters=window, settings=limited)

        def by_org(part: Part) -> dict[str, int]:
            counted = self._ch.query(part.group.by_org_sql, parameters=window, settings=limited)
            return {str(org): int(events) for org, events in counted.result_rows}

        def read(part: Part) -> list[Found]:
            rows = self._ch.query(
                part.sql, parameters=window, settings={**limited, **READ_LIMITS}
            ).result_rows
            return part.found(rows)

        def insert(group: RuleGroup, listed: Sequence[tuple[Found, Event]]) -> None:
            at = 0
            for count, chunk in detections(listed):
                self._mark_untold(spec.hunt_id, stored)
                stored.unsure = True
                landed = 0
                for _ in range(2):
                    self._coord.check_lease(spec.hunt_id)
                    landed += written_rows(
                        self._ch.command(
                            group.insert_sql(columns),
                            parameters=window,
                            settings=limited,
                            external_data=chunk,
                        )
                    )
                    if landed >= count:
                        break
                else:
                    # A write may land and still fail, so the table says what it has.
                    [[landed]] = self._ch.query(
                        group.stored_sql,
                        parameters=window,
                        settings=limited,
                        external_data=chunk,
                    ).result_rows
                    if landed < count:
                        raise HuntFaultError(
                            f"{count - landed} of {count} matches weren't stored: "
                            "the replica that wrote them may be behind"
                        )
                stored.unsure = False
                fresh = [pair for pair in listed[at : at + count] if id(pair[1]) not in counted]
                counted.update(id(event) for _one, event in fresh)
                stored.add_chunk(fresh)
                at += count

        def store(part: Part, found: Sequence[Found]) -> dict[tuple[str, str], str]:
            """Store the matches, returning why those of a rule and org were refused."""

            def write() -> None:
                insert(part.group, [(one, event) for one in found for event in one.first])

            try:
                write()
            except HuntFaultError:
                raise
            except Exception as exc:
                if len(found) > 1 and fewer_may_run(exc):
                    middle = len(found) // 2
                    return store(part, found[:middle]) | store(part, found[middle:])
                if fault := tried_alone(write, exc, lambda: read(part)):
                    [one] = found
                    stored.unsure = False
                    return {(one.rule.rule_id, one.org): fault_message(fault)}
            return {}

        def run(part: Part) -> dict[str, Miss]:
            nonlocal written
            found = read(part)
            counted.clear()
            refused = store(part, found) if found else {}
            now_ms = began_ms + (time.monotonic() - began) * 1000
            for one in found:
                rule_id = one.rule.rule_id
                matched[rule_id] = matched.get(rule_id, 0) + one.matches + one.stored
                reason = refused.get((rule_id, one.org), "")
                if not reason:
                    written += one.stored + len(one.first)
                    self._metrics.detection_latency(
                        spec.hunt_id, ((now_ms - loaded) / 1000 for loaded, *_ in one.first)
                    )
                if reason or one.matches > len(one.first):
                    self._summarise_found(
                        spec, part.group, one, fire, settings | self._memory, unwritten=reason
                    )
                    written += 1
                    if reason:
                        stored.refusals += 1
                        landed = sum(id(event) in counted for event in one.first)
                        stored.refused[rule_id] += one.matches - landed
                    elif one.first:
                        stored.add(rule_id, 1, 0)
            orgs: dict[str, set[str]] = {}
            for rule_id, org in refused:
                orgs.setdefault(rule_id, set()).add(org)
            return {
                rule_id: Miss(reason, frozenset(orgs[rule_id]))
                for (rule_id, _org), reason in refused.items()
            }

        turn = self._parts_of(spec, fire)
        kept = turn.kept
        queue = PartQueue(
            turn.parts,
            patience=failing_seconds(spec.interval_seconds),
            back=turn.back,
            allowance=max(spec.interval_seconds / 5, seconds),
            apart=turn.apart,
            apart_allowance=(share := spec.interval_seconds / 5 - kept.owed),
        )
        for part in turn.idle:
            queue.leave(part, turn.reasons)
        try:
            queue.work(Calls(run, read, probe, by_org))
            kept.owed = max(0.0, queue.apart_seconds - share)
        finally:
            kept.parts = queue.parts + turn.idle
            kept.refused |= queue.refused
            kept.cut += queue.cut
            self._note_tries(spec, fire, queue)
        for part in queue.waiting:
            if not part.apart:
                queue.leave(part, turn.reasons)
        missed = kept.refused | queue.missed
        self._join_after(kept, spec, fire, missed.keys(), settled=queue.settled)
        return written, missed, queue.partly, matched

    @staticmethod
    def _join_after(
        kept: _Kept, spec: HuntSpec, fire: int, missed: Collection[str], *, settled: bool
    ) -> None:
        """Set when the parts are written whole again, after a fire that finished.

        That is the next fire where each part cut up held a rule that *missed*. Parts cut up
        with none are too slow together, and those set apart are too, so they are left a while.
        So are the orgs of one rule, whose matches are too many for one result.
        """
        crowded = any(len(cut) == 1 or set(cut).isdisjoint(missed) for cut in kept.cut)
        apart = any(part.apart for part in kept.parts)
        if crowded or (kept.join_at is None and (apart or kept.cut or settled)):
            wait = max(REJOIN_SECONDS, 2 * spec.interval_seconds)
            kept.join_at = fire + (wait if crowded or apart else 1)
        kept.cut.clear()

    def _rest_of(self, spec: HuntSpec, statement: HuntStatement) -> Rest | None:
        """The rest of a rule that runs by itself beside batches."""
        if not spec.batches or self._failures is None:
            return None
        return self._failures.rule_rest(spec.hunt_id, statement, statement.tenant_ids)

    def _note_tries(self, spec: HuntSpec, fire: int, queue: PartQueue) -> None:
        """Set or end the rest of each rule the fire tried."""
        if self._failures is None:
            return
        parts = queue.parts
        for part, missed in queue.ended:
            for rule_id in () if part.apart else part.rule_ids:
                miss = missed.get(rule_id)
                self._failures.rule_ran(
                    spec.hunt_id,
                    part.group.rules[rule_id],
                    fire,
                    spec.interval_seconds,
                    None if miss is None or miss.orgs else miss.reason,
                    _rested_for(part, parts),
                )

    def run(self, spec: HuntSpec, scheduled_start: int) -> int:
        """Execute the incremental window. Return the new watermark (= window end).

        Raises:
            NoHuntCustomers: a rules hunt names no customer, so it reads no org. The
                watermark does NOT advance.
            UnknownHuntCustomers: a rules hunt holds a customer with no stored tenant
                ids. The watermark does NOT advance, so no customer's window is lost.
            EmptyHuntQuery: the hunt has no statement to run, because a rule it names
                was refused or it names none. The watermark does NOT advance.
                Raised unlogged: the runner logs it with its back-off.
        """
        stored = self._stored[spec.hunt_id] = _Stored()
        runs_none = spec.idle or bool(spec.missed_rules)
        if spec.customers is not None and not spec.customers and not runs_none:
            raise NoHuntCustomers(
                f"hunt {spec.hunt_id} names no customers, so it reads no org: the fire "
                "is refused and the watermark is held until the hunt names one"
            )
        if spec.unresolved_customers:
            raise UnknownHuntCustomers(
                f"hunt {spec.hunt_id} names customers the engine resolved to no tenant ids "
                f"({', '.join(spec.unresolved_customers)}): the fire is refused and the "
                "watermark is held until the hunt is saved again through the API"
            )
        statements = [statement for statement in spec.queries if statement.sql.strip()]
        skipped = _skipped(spec)
        if not statements and not spec.batches and not runs_none:
            raise EmptyHuntQuery(
                f"hunt {spec.hunt_id} has no query to run: its rules compiled to nothing, "
                "so the watermark is held and this fire is a failure, not a clean run"
                + (f". {skipped}" if skipped else "")
            )

        last = self._coord.get_watermark(spec.hunt_id)
        first = None
        if last is None:
            first = self._coord.pin_first_fire(spec.hunt_id, scheduled_start)
        start, end = window(last, scheduled_start, spec.interval_seconds, first_fire=first)
        released = self._released.pop(spec.hunt_id, None)
        if released is not None and released[0] != scheduled_start:
            released = None
        dedupes = bool(spec.batches) or any(s.target is not None for s in statements)
        # Where a fire the cap let go ran short of the safe horizon, re-read from there.
        safe_from = None
        if dedupes:
            safe_from = self._coord.get_safe_horizon_mark(spec.hunt_id, SAFE_FROM)
        complete = start if safe_from is None else min(start, safe_from)
        overlap_start = read_from(complete, last, self._overlap)
        settings = query_settings(spec.hunt_id, scheduled_start, self._workload)
        # The server's clock before this fire writes, which tells its detections from earlier ones.
        began_ms = None
        if dedupes:
            began_ms = int(
                self._ch.query(
                    "SELECT toUnixTimestamp64Milli(now64(3))", settings=settings
                ).result_rows[0][0]
            )
            if self._alerts:
                mark = self._coord.get_safe_horizon_mark(spec.hunt_id, UNTOLD)
                stored.untold = stored.marked = mark is not None
                # No try at this window stored anything before the window's start.
                stored.since = max(mark, start * 1000) if mark else began_ms
        began = time.monotonic()
        written = 0
        failed: Mapping[str, str] = {}
        partly: Collection[str] = ()
        matched: dict[str, int] = {}
        if spec.batches and began_ms is not None:
            written, failed, partly, matched = self._run_batches(
                spec,
                scheduled_start,
                start=start,
                read_start=overlap_start,
                end=end,
                seconds=statement_seconds(spec.interval_seconds, complete, end),
                settings=settings,
                began_ms=began_ms,
                stored=stored,
            )
        missed = {**spec.missed_rules, **spec.skipped_rules, **failed}
        alone: set[str] = set()
        partly = set(partly)
        batched_per_minute = sum(matched.values()) * 60 / (end - complete)
        for statement in statements:
            rest = self._rest_of(spec, statement)
            if rest is not None and rest.covers(scheduled_start):
                missed[statement.rule_id] = rest.said_at(scheduled_start)
                alone.add(statement.rule_id)
                continue
            # A compiled statement runs under the org row policies. A direct query has no
            # source and no org: it is trusted SQL, so it keeps the runner's own role.
            fence = rule_settings(spec.tenant_ids) if statement.source else {}
            # To be sure, to be sure. -- Derek
            read_start = overlap_start if statement.target is not None else start
            pred = predicate(read_start, end, spec.timestamp_field, row=statement.row)
            unseen = self._unseen(spec, statement, read_start, end)
            self._overlap_read(
                spec,
                statement.source,
                statement.target,
                [statement.rule_id],
                start,
                read_start,
                end,
                settings,
            )
            # INSERT INTO <target> SELECT ... WHERE {window}. log_comment attributes
            # the query in system.query_log. Workload (if configured) puts it in a CH
            # fair-share class.
            sql = statement.sql.replace(WINDOW_TOKEN, pred).replace(UNSEEN_TOKEN, unseen)
            result = None

            def write(sql=sql, fence=fence, dedupes=statement.target is not None) -> None:
                nonlocal result
                self._coord.check_lease(spec.hunt_id)
                if dedupes:
                    self._mark_untold(spec.hunt_id, stored)
                    stored.unsure = True
                result = self._ch.command(sql, settings=settings | fence)
                stored.unsure = False

            fault = None
            try:
                write()
            except HuntFaultError:
                raise
            except Exception as exc:
                if not spec.batches:
                    raise
                # It may have stored some all the same, and no later write finds those again.
                stored.untold = True
                # The hunt's other rules aren't held for the fault of one of them.
                probe = partial(
                    self._ch.query,
                    spec.batches[0].probe_sql,
                    parameters=window_parameters(read_start, end),
                    settings=settings | fence,
                )
                fault = tried_alone(write, exc, probe, again=rest is None)
            if spec.batches and self._failures is not None:
                self._failures.rule_ran(
                    spec.hunt_id,
                    statement,
                    scheduled_start,
                    spec.interval_seconds,
                    fault_message(fault, orgs=statement.tenant_ids) if fault else None,
                    statement.tenant_ids,
                )
            if fault:
                missed[statement.rule_id] = fault_message(fault, orgs=statement.tenant_ids)
                alone.add(statement.rule_id)
                continue
            rows = written_rows(result)
            written += rows
            stored.add(statement.rule_id, rows, rows)
            found = rows
            if began_ms is not None and rows and self._metrics.enabled:
                self._detection_latency(spec, statement, began_ms, read_start, end, settings)
            inserted = rows
            if statement.cap and rows >= statement.cap:
                # The count runs after the insert, so it leaves out only what earlier fires wrote.
                earlier = self._unseen(spec, statement, read_start, end, before_ms=began_ms)
                count_sql = statement.count_sql.replace(WINDOW_TOKEN, pred)
                count_sql = count_sql.replace(UNSEEN_TOKEN, earlier)
                rows, unknown, found = self._summarise_cap(
                    spec, statement, scheduled_start, count_sql, settings, fence
                )
                written += rows
                stored.add(statement.rule_id, rows, max(0, found - inserted))
                if unknown:
                    missed[statement.rule_id] = unknown
                    partly.add(statement.rule_id)
            if found and statement.rule_id:
                matched[statement.rule_id] = matched.get(statement.rule_id, 0) + found
        # Advance ONLY after every statement committed (crash-safe resume).
        # What the next fire must know lands before the watermark, so a crash between
        # them has the window read again. What it may forget lands after.
        self._coord.check_lease(spec.hunt_id)
        if missed or spec.batches:
            tried = {statement.rule_id for statement in statements}
            tried.update(*(group.rules for group in spec.batches))
            self._coord.record_misses(
                spec.hunt_id,
                scheduled_start,
                missed,
                (complete, end),
                partly=(spec.missed_rules.keys() & tried - failed.keys() - alone) | partly,
            )
        short_of = None
        if released is not None and dedupes:
            # A horizon the cap could not read leaves this fire's whole window to re-read.
            short_of = complete if released[2] else released[1]
        if short_of is not None:
            self._coord.set_safe_horizon_mark(spec.hunt_id, SAFE_FROM, short_of)
        # Timed before the estimate, which is a preview read and not part of the fire.
        elapsed = time.monotonic() - began
        window_minutes, estimate = self._execution_cost(spec, batched_per_minute)
        rows, tell = stored.told
        if self._alerts and stored.untold:
            # A replica that lags counts fewer than this try stored.
            counted, by_rule = self._stored_since(spec, stored.since, settings)
            rows, tell = max(rows, counted), tell | by_rule
        with self.alert_turn(spec.hunt_id, scheduled_start):
            alert = self._alerts.start(spec, scheduled_start, rows, tell) if self._alerts else None
            self._coord.check_lease(spec.hunt_id)
            # Past the watermark no fire would find these matches again, so their alert is stored first.
            self._coord.record_run(
                spec.hunt_id,
                scheduled_start,
                written,
                error=skipped,
                duration_ms=elapsed * 1000,
                cost_window_minutes=window_minutes,
                cost_estimate=estimate,
                alert=alert,
            )
            stored.on_row = True
        if stored.marked:
            self._clear_untold(spec.hunt_id)
        self._coord.check_lease(spec.hunt_id)
        self._coord.set_watermark(spec.hunt_id, end)
        del self._stored[spec.hunt_id]
        self._recorded[spec.hunt_id] = scheduled_start
        if released is not None:
            self._clear_safe_horizon(
                spec.hunt_id, safe_from=short_of is None and safe_from is not None
            )
        # The ONE line a fire leaves behind: without it a hunt that stops finding
        # anything is indistinguishable from a hunt that stopped running (#357).
        logger.info(
            "hunt fire complete",
            hunt_id=spec.hunt_id,
            fire=scheduled_start,
            rows_written=written,
            duration_seconds=round(elapsed, 3),
        )
        self._metrics.rows_written(spec.hunt_id, written)
        self._metrics.rules_missed(spec.hunt_id, len(missed))
        if self._alerts and alert:
            self._alerts.send(spec, scheduled_start, alert)
        return end

    def failed_alert(self, spec: HuntSpec, stopped: str | None) -> RunAlert | None:
        """The alert the hunt's failed fire owes, for its run row to hold.

        Args:
            spec: The hunt whose fire failed.
            stopped: Why the runner stops the hunt over it, or None.

        Returns:
            The alert, or None when nothing is owed, it can't be written or the row holds
            it already.
        """
        self._covered.discard(spec.hunt_id)
        stored = self._stored.pop(spec.hunt_id, None) or _Stored()
        if self._alerts is None or (stored.on_row and stopped is None):
            return None
        # The matches on the row are joined from there.
        found = _Stored() if stored.on_row else stored
        try:
            rows, tell = found.told
            alert = self._alerts.failed(spec, rows, tell, None)
            covers = alert is not None or not rows
            if stopped is not None:
                alert = self._alerts.failed(spec, rows, tell, stopped)
        except Exception as exc:  # the failure itself is still recorded
            logger.error("failed fire's alert not written", hunt_id=spec.hunt_id, error=str(exc))
            return None
        if covers and found.marked and not (found.untold or found.unsure):
            self._covered.add(spec.hunt_id)
        return alert

    def alert_kept(self, hunt_id: str) -> None:
        """Note that the fire's row holds the last :meth:`failed_alert`."""
        if hunt_id in self._covered:
            self._covered.discard(hunt_id)
            self._clear_untold(hunt_id)

    def _mark_untold(self, hunt_id: str, stored: _Stored) -> None:
        """Mark the hunt before a try first stores, so the next knows if this one stopped."""
        if self._alerts and not stored.marked:
            self._coord.set_safe_horizon_mark(hunt_id, UNTOLD, stored.since)
            stored.marked = True

    def _stored_since(
        self, spec: HuntSpec, since_ms: int, settings: dict[str, str]
    ) -> tuple[int, Counter[str]]:
        """The rows the hunt's results tables took from *since_ms* on, and each rule's matches.

        A summary row stands for the matches it says weren't written.
        """
        targets = {statement.target for statement in spec.queries if statement.target}
        targets.update(group.target for group in spec.batches)
        summary = f"matched_uuid = toUUID({quote_literal(NIL_UUID)})"
        left_out = " - ".join(
            f"toInt64OrZero(toString(_json.{key}))" for key in ("matched", "written")
        )
        rows, matched = 0, Counter()
        for target in sorted(targets):
            counted = self._ch.query(
                f"SELECT rule_id, count(), sum(if({summary}, {left_out}, 1)) "  # noqa: S608 - quoted target, literals
                f"FROM {_quoted(target)} WHERE hunt_name = {quote_literal(spec.hunt_id)} "
                f"AND UUIDv7ToDateTime(_uuid) >= fromUnixTimestamp64Milli({int(since_ms)}) "
                "GROUP BY rule_id",
                settings=settings,
            )
            for rule_id, stored, matches in counted.result_rows:
                rows += int(stored)
                matched[rule_id] += int(matches)
        return rows, matched

    def _clear_untold(self, hunt_id: str) -> None:
        """Clear the mark. One left set only has matches told again, so a failure is logged."""
        try:
            self._coord.set_safe_horizon_mark(hunt_id, UNTOLD, 0)
        except Exception as exc:
            logger.warning("hunt untold mark not cleared", hunt_id=hunt_id, error=str(exc))

    @contextmanager
    def alert_turn(self, hunt_id: str, fire: int) -> Generator[None]:
        """Hold the claim a resend takes while a row with a waiting alert is rewritten.

        A sender that stopped frees it within one lease. Past that the row is written
        without it, so a destination may get the message twice and none misses it.
        """
        if self._alerts is None or self._coord.waiting_alert(hunt_id, fire)[0] is None:
            yield
            return
        key = f"{hunt_id}{ALERT_MARK}"
        for _ in range(math.ceil(self._coord.lease_seconds / _ALERT_POLL_SECONDS) + 1):
            self._coord.check_lease(hunt_id)
            if self._coord.try_claim(key, fire):
                # The client waits longer than a lease for a write, so the claim is renewed.
                with self._coord.held(key, fire):
                    yield
                return
            self._sleep(_ALERT_POLL_SECONDS)
        logger.warning(
            "hunt alert still being sent after a whole lease, so its run is written beside it",
            hunt_id=hunt_id,
            fire=fire,
        )
        yield

    def joined_alert(self, spec: HuntSpec, fire: int, alert: RunAlert) -> RunAlert:
        """*alert* with the message the fire's row still waits on, for the row to hold both."""
        return self._alerts.joined(spec.hunt_id, fire, alert) if self._alerts else alert

    def send_unrecorded(self, spec: HuntSpec, alert: RunAlert) -> None:
        """Send an alert no run row holds, once to each destination."""
        if self._alerts:
            self._alerts.send_unrecorded(spec, alert)

    def retry_alerts(self) -> None:
        """Try again every alert a destination missed that is due. It never raises."""
        if self._alerts:
            self._alerts.retry()

    def _summarise_cap(
        self,
        spec: HuntSpec,
        statement: HuntStatement,
        fire: int,
        count_sql: str,
        settings: dict[str, str],
        fence: dict[str, str],
    ) -> tuple[int, str, int]:
        """Count a statement that filled its cap, and record what it left out.

        The count runs only here, so a run under its cap pays nothing for it. It runs the
        rule's condition again, so it goes out under *fence* as the insert did, and
        read-only as the insert can't be. A failure is returned rather than raised: the
        capped rows are committed, and failing the run would hold the window and write
        them again next fire.

        Returns:
            Rows written, 1 for the summary row and 0 where nothing was left out, why what
            was left out isn't known, and how many records matched, the cap where that is why.
        """
        try:
            counted = self._ch.query(count_sql, settings=settings | fence | {"readonly": "1"})
            runtime = dict(zip(counted.column_names, counted.result_rows[0], strict=True))
            matched = int(runtime.pop(MATCHED))
            if matched <= statement.cap:
                return 0, "", matched
            self._write_summary(
                spec,
                fire,
                statement.rule_id,
                statement.summary_sql,
                {**statement.summary_params, **runtime},
                matched=matched,
                cap=statement.cap,
                settings=settings,
            )
        except ClickHouseError as exc:
            logger.error(
                "hunt detection cap summary failed; the capped rows stand without it",
                hunt_id=spec.hunt_id,
                rule_id=statement.rule_id,
                fire=fire,
                cap=statement.cap,
                error=str(exc),
            )
            return (
                0,
                f"it stored {statement.cap} matches, its cap, and those left out "
                f"weren't counted: {caller_message(exc)}",
                statement.cap,
            )
        return 1, "", matched

    def _summarise_found(
        self,
        spec: HuntSpec,
        group: RuleGroup,
        found: Found,
        fire: int,
        settings: dict[str, str],
        *,
        unwritten: str = "",
    ) -> None:
        """Record what a Sigma rule left out for one org at its cap, or all of it if *unwritten*.

        Raises:
            HuntFaultError: The results table doesn't take the row.
        """
        rule = found.rule
        write = partial(
            self._write_summary,
            spec,
            fire,
            rule.rule_id,
            summary_sql(HuntResultSchema(), *group.target),
            {
                "dfe_rule_id": rule.rule_id,
                "dfe_rule_name": rule.name,
                "dfe_source_table": group.source[1],
                "dfe_hunt_name": spec.hunt_id,
                "dfe_severity": rule.severity,
                "dfe_rule_author": rule.author,
                "dfe_rule_tags": list(rule.tags),
                "dfe_last_ts": found.last_ts,
                "dfe_last_load": found.last_load,
                "dfe_org": found.org,
            },
            matched=found.matches + found.stored,
            cap=found.stored + (0 if unwritten else len(found.first)),
            settings=settings,
            unwritten=unwritten,
        )
        try:
            write()
        except ClickHouseError:
            try:
                write()
            except ClickHouseError as shut:
                raise HuntFaultError(
                    f"the results table takes no row: {caller_message(shut)}"
                ) from shut

    def _write_summary(
        self,
        spec: HuntSpec,
        fire: int,
        rule_id: str,
        sql: str,
        parameters: Mapping[str, Any],
        *,
        matched: int,
        cap: int,
        settings: dict[str, str],
        unwritten: str = "",
    ) -> None:
        """Write the row saying how many matches a rule's cap left out, and count them.

        With *unwritten* it says instead that none could be stored, and why.
        """
        summary = {"dfe_capped": True, "matched": matched, "written": cap, "rule_id": rule_id}
        if unwritten:
            summary["error"] = unwritten
        self._coord.check_lease(spec.hunt_id)
        self._ch.command(
            sql, parameters={**parameters, SUMMARY: json.dumps(summary)}, settings=settings
        )
        if unwritten:
            return
        dropped = matched - cap
        logger.warning(
            "hunt rule hit its detection cap",
            hunt_id=spec.hunt_id,
            rule_id=rule_id,
            fire=fire,
            matched=matched,
            written=cap,
            dropped=dropped,
        )
        self._metrics.detections_capped(spec.hunt_id, rule_id, dropped=dropped)
