#  Project:      dfe-engine
#  File:         hunts/runner.py
#  Purpose:      The pull-based runner tick: due -> claim -> execute (CH-only)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""One cycle of the multi-pod hunt runner, coordinated entirely through ClickHouse.

``tick`` is the unit a long-running worker repeats: for each due hunt that has not
already completed this fire and is not already running, claim it (the shared lease
-> never double-run) and execute it, up to the global cap. A refused claim means
another worker holds the hunt, or this claim landed too late and lapses unrun.
Pull-based -> no hunt is assigned to a pod. Add a pod and it competes for claims.
Kill one and its lease expires and is reclaimed. The daemon loop is a thin
``while: tick(); sleep`` wrapper around this.

A due fire the safe horizon has not reached yet is skipped before its claim and
stays due, so the next poll checks again. It is neither a failure nor a back-off.

An operator's run-now arrives the same way: the API writes a fire into hunt_run and
the next tick picks it up. Nothing pushes at the runner, so a run-now needs no
listener and behaves like any other fire once claimed.

Every tick opens with a heartbeat, before the due/claim/execute work. That is what
tells the API a runner exists: an idle runner holds no lease, so without the beat a
healthy stack with nothing due is indistinguishable from no runner at all.

The tick also reports itself through :mod:`dfe_engine.hunts.runner_metrics` - the
backlog gauge, the claim outcome, and a counter plus a duration per fire - so a
runner that stops firing is visible in telemetry rather than only as an absence of
detection rows.

A hunt that fell behind reads at most :data:`CATCH_UP_SECONDS` or two intervals a fire,
whichever is longer, so an outage of hours isn't one read.

A fire that fails leaves its watermark where it was, so the same fire is due on
the very next poll. :class:`HuntFailures` holds such a hunt back for a doubling,
capped wait instead, and logs the failure when it starts, when its cause changes,
on a slow reminder, and when the hunt runs again. A hunt over a table that does not
exist yet is the common case: it cannot run until the table is created, and then it
resumes on its own within one capped wait. An operator's run-now goes through the
wait once.

An alert a destination missed waits on its fire's hunt_run row, and each tick tries
again those that are due once its fires are done.

The runner asks ``leveller`` each tick which offsets apply, so switching the schedule
mode needs no restart.
"""

import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass

from clickhouse_connect.driver.exceptions import ClickHouseError
from scalo.logger import logger

from dfe_engine.backoff import jittered
from dfe_engine.clickhouse.errors import (
    ErrorCategory,
    caller_message,
    classify,
    parse_code,
    passed_its_own_limit,
)
from dfe_engine.clickhouse.lease import is_quorum_refusal
from dfe_engine.hunts.ch_coordinator import ChCoordinator, LeaseLostError
from dfe_engine.hunts.hunt_spec import HuntSpec, HuntStatement, unread_of
from dfe_engine.hunts.rule_batches import (
    LONGEST_REST,
    BatchRule,
    HuntFaultError,
    HuntPausedError,
    Rest,
)
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics
from dfe_engine.hunts.schedule import latest_fire, learned_offsets
from dfe_engine.hunts.smoothing import PhaseSmoother
from dfe_engine.hunts.worker import (
    EmptyHuntQuery,
    HuntWorker,
    NoHuntCustomers,
    UnknownHuntCustomers,
)
from dfe_engine.settings import (
    FAILURE_BACKOFF_INITIAL_SECONDS,
    FAILURE_BACKOFF_MAX_SECONDS,
    FAILURE_REMINDER_SECONDS,
    PHASE_SPREAD_FRACTION,
    HuntsSettings,
)

EMPTY_QUERY_REASON = "empty_query"
"""The failure reason for a hunt whose rules compiled to nothing."""

NO_CUSTOMERS_REASON = "no_customers"
"""The failure reason for a rules hunt naming no customer, so reading no org."""

UNKNOWN_CUSTOMERS_REASON = "unknown_customers"
"""The failure reason for a rules hunt holding a customer with no stored tenant ids."""

CATCH_UP_SECONDS = 3600
"""The most one fire of a hunt that is behind reads, or two intervals where that is longer."""


def failure_reason(exc: BaseException) -> str:
    """A bounded label for why a fire failed: a ClickHouse category or a hunt's own refusal."""
    if isinstance(exc, NoHuntCustomers):
        return NO_CUSTOMERS_REASON
    if isinstance(exc, UnknownHuntCustomers):
        return UNKNOWN_CUSTOMERS_REASON
    if isinstance(exc, EmptyHuntQuery):
        return EMPTY_QUERY_REASON
    if isinstance(exc, HuntFaultError) and exc.__cause__ is not None:
        return classify(exc.__cause__).value
    return classify(exc).value


@dataclass(slots=True)
class _Failing:
    """One hunt that has failed every fire since ``since``."""

    failures: int
    cause: str
    since: int
    logged_at: int
    retry_at: float
    request_tried: int | None = None
    """The operator run-now the last attempt served, so the same request is not served twice."""


def _rest_key(
    hunt_id: str, rule: BatchRule | HuntStatement, orgs: tuple[str, ...]
) -> tuple[str, ...]:
    return (hunt_id, rule.rule_id, *(rule.source or ()), *(rule.target or ()), *orgs)


class HuntFailures:
    """Which hunts are failing, and when each may be tried again.

    Kept outside :class:`HuntRunner` because the CLI rebuilds the runner whenever
    it reloads the specs, and a rebuild must not restart a hunt's wait.

    Args:
        initial_seconds: The wait after the first failure. Each further failure doubles it
            (``hunts.failure_backoff_initial_seconds``).
        max_seconds: The cap on that wait (``hunts.failure_backoff_max_seconds``).
        reminder_seconds: How often a failure that has not changed is logged again
            (``hunts.failure_reminder_seconds``).
        jitter: Spreads each wait, so hunts that failed together retry apart.
        autodisable_failures: Resource-limit failures within the window that stop the
            hunt (``hunts.autodisable.failures``), 0 for never.
        autodisable_window: Seconds the failures are counted over
            (``hunts.autodisable.window_seconds``).
    """

    def __init__(
        self,
        *,
        initial_seconds: float = FAILURE_BACKOFF_INITIAL_SECONDS,
        max_seconds: float = FAILURE_BACKOFF_MAX_SECONDS,
        reminder_seconds: float = FAILURE_REMINDER_SECONDS,
        jitter: Callable[[float], float] = jittered,
        autodisable_failures: int = 0,
        autodisable_window: float = 3600.0,
    ) -> None:
        self._initial = initial_seconds
        self._max = max_seconds
        self._reminder = reminder_seconds
        self._jitter = jitter
        self._failing: dict[str, _Failing] = {}
        # Fires each hunt has completed in a row, no more than the catch-up's exponent needs.
        self.completed: dict[str, int] = {}
        self._autodisable_failures = autodisable_failures
        self._autodisable_window = autodisable_window
        # Resource-limit failure times per hunt, inside the window.
        self._limit_hits: dict[str, deque[int]] = {}
        self._rests: dict[tuple[str, ...], Rest] = {}
        # Auto-disables hunt_state has not taken, by hunt: (reason, when).
        self.unrecorded_stops: dict[str, tuple[str, int]] = {}

    @classmethod
    def from_settings(
        cls, hunts: HuntsSettings, *, jitter: Callable[[float], float] = jittered
    ) -> HuntFailures:
        """The tracker a deployment's ``hunts.failure_*`` settings describe."""
        autodisable = hunts.autodisable
        return cls(
            initial_seconds=hunts.failure_backoff_initial_seconds,
            max_seconds=hunts.failure_backoff_max_seconds,
            reminder_seconds=hunts.failure_reminder_seconds,
            jitter=jitter,
            autodisable_failures=autodisable.failures if autodisable.enabled else 0,
            autodisable_window=autodisable.window_seconds,
        )

    def retry_at(self, hunt_id: str) -> float | None:
        """When a failing hunt may next be tried, or None when it is not failing."""
        state = self._failing.get(hunt_id)
        return state.retry_at if state is not None else None

    def held(self, hunt_id: str, now: int, requested: int | None = None) -> bool:
        """Whether the hunt is still waiting out the back-off from its last failure.

        An operator's run-now goes through once. It stays pending until a fire
        succeeds, so serving it on every poll would bring back the retry this holds off.

        Args:
            hunt_id: The hunt.
            now: The tick's clock.
            requested: The fire of the hunt's outstanding run-now, if it has one.

        Returns:
            True when this tick should skip the hunt.
        """
        state = self._failing.get(hunt_id)
        if state is None:
            return False
        if requested is not None and requested != state.request_tried:
            return False
        return now < state.retry_at

    def retain(self, specs: Mapping[str, HuntSpec]) -> None:
        """Forget every hunt *specs* lacks and each rule its hunt dropped, unread hunts apart."""
        unread = unread_of(specs)
        keep = set(specs) | unread
        for hunt_id in self.completed.keys() - keep:
            del self.completed[hunt_id]
        for hunt_id in [h for h in self._failing if h not in keep]:
            del self._failing[hunt_id]
        for hunt_id in [h for h in self._limit_hits if h not in keep]:
            del self._limit_hits[hunt_id]
        for hunt_id in set(self.unrecorded_stops) - keep:
            del self.unrecorded_stops[hunt_id]
        self._rests = {
            key: rest
            for key, rest in self._rests.items()
            if key[0] in unread
            or (
                key[0] in specs
                and (
                    rest.rule in specs[key[0]].queries
                    or any(
                        g.rules.get(rest.rule.rule_id) == rest.rule for g in specs[key[0]].batches
                    )
                )
            )
        }

    def rule_rest(
        self, hunt_id: str, rule: BatchRule | HuntStatement, orgs: tuple[str, ...] = ()
    ) -> Rest | None:
        """The rest a rule was given if its last try missed and it is unchanged.

        *orgs* are those it was tried for, or none for every one of its own.
        """
        rest = self._rests.get(_rest_key(hunt_id, rule, orgs))
        return rest if rest is not None and rest.rule == rule else None

    def rule_ran(
        self,
        hunt_id: str,
        rule: BatchRule | HuntStatement,
        fire: int,
        interval: int,
        missed: str | None,
        orgs: tuple[str, ...] = (),
    ) -> None:
        """Record what a rule's try came to, *missed* being why it failed if it did.

        Each miss in a row doubles the wait, from one interval to a day or one interval,
        whichever is longer. A try for every org that works ends the rests for some of them.
        """
        key = _rest_key(hunt_id, rule, orgs)
        last = self.rule_rest(hunt_id, rule, orgs)
        self._rests.pop(key, None)
        if missed is None:
            if not orgs:
                self._rests = {k: v for k, v in self._rests.items() if k[: len(key)] != key}
            return
        wait = min(interval if last is None else last.wait * 2, max(LONGEST_REST, interval))
        self._rests[key] = Rest(rule, missed, fire, wait)

    def limit_tripped(self, hunt_id: str, now: int, exc: BaseException) -> str | None:
        """Count a resource-limit failure and say whether it is the one that stops the hunt.

        Only a limit the statement passed by itself counts, never a shortage of the server's,
        a syntax, access or connection failure. Returns the reason to record
        (``resource_limit:<code>``) when the window now holds ``autodisable_failures``
        hits, else None.
        """
        if self._autodisable_failures <= 0 or isinstance(exc, HuntFaultError):
            return None
        if classify(exc) is not ErrorCategory.RESOURCE_LIMIT or not passed_its_own_limit(exc):
            return None
        hits = self._limit_hits.setdefault(hunt_id, deque())
        hits.append(now)
        while hits and now - hits[0] > self._autodisable_window:
            hits.popleft()
        if len(hits) < self._autodisable_failures:
            return None
        hits.clear()
        return f"{ErrorCategory.RESOURCE_LIMIT.value}:{parse_code(exc)}"

    def failed(
        self,
        hunt_id: str,
        fire: int,
        now: int,
        exc: BaseException,
        requested: int | None = None,
    ) -> None:
        """Record a failed fire, set the hunt's next attempt, and log it if it is news.

        Args:
            hunt_id: The hunt.
            fire: The fire that failed.
            now: The tick's clock.
            exc: What the fire raised.
            requested: The run-now this attempt served, if the hunt had one outstanding.
        """
        reason = failure_reason(exc)
        cause = f"{reason}:{parse_code(exc.__cause__ or exc)}"
        state = self._failing.get(hunt_id)
        if state is None:
            state = _Failing(failures=0, cause=cause, since=now, logged_at=now, retry_at=now)
            self._failing[hunt_id] = state
            news = True
        else:
            news = cause != state.cause or now - state.logged_at >= self._reminder
        state.failures += 1
        state.cause = cause
        state.request_tried = requested
        # The exponent stops growing long after the cap holds, or it would pass a float's range.
        doubled = 0 if isinstance(exc, HuntPausedError) else min(state.failures - 1, 64)
        wait = self._jitter(min(self._max, self._initial * 2**doubled))
        state.retry_at = now + wait
        if not news:
            return
        state.logged_at = now
        # A hunt fault's own text is what a caller may read, and its cause holds ClickHouse's.
        fault = f" ({exc.__cause__})" if isinstance(exc, HuntFaultError) else ""
        # A table that does not exist yet is a hunt waiting on a deploy, not a fault in it.
        log = logger.warning if reason == ErrorCategory.NOT_FOUND else logger.error
        log(
            "hunt fire failed",
            hunt_id=hunt_id,
            fire=fire,
            reason=reason,
            error=f"{exc}{fault}",
            failures=state.failures,
            failing_seconds=now - state.since,
            retry_in_seconds=round(wait, 1),
        )

    def succeeded(self, hunt_id: str, fire: int, now: int) -> None:
        """Record a fire that ran, logging the recovery of a hunt that had been failing."""
        state = self._failing.pop(hunt_id, None)
        if state is None:
            return
        logger.info(
            "hunt fire recovered",
            hunt_id=hunt_id,
            fire=fire,
            failures=state.failures,
            failing_seconds=now - state.since,
        )


class HuntRunner:
    """Ties the spread/cap decision to the ClickHouse coordinator + worker."""

    def __init__(
        self,
        coordinator: ChCoordinator,
        worker: HuntWorker,
        specs: dict[str, HuntSpec],
        cap: int = 8,
        poll_seconds: float = 15.0,
        metrics: HuntRunnerMetrics | None = None,
        failures: HuntFailures | None = None,
        phase_fraction: float = PHASE_SPREAD_FRACTION,
        leveller: Callable[[], PhaseSmoother | None] = lambda: None,
    ) -> None:
        self._coord = coordinator
        # Hunts this runner stopped, kept so a failed hunt_state read still skips them.
        self._stopped: dict[str, str] = {}
        # hunts.phase_spread_fraction: the same value publish_schedule writes for KEDA.
        self._phase_fraction = phase_fraction
        # Asked once a tick. A smoother means the auto leveller is on: read the offsets KEDA
        # scales on, and run its cycle after the fires. None means hash offsets, no reads.
        self._leveller = leveller
        self._worker = worker
        self._specs = specs
        self._cap = cap
        # Beaten into the heartbeat: a reader judges this runner against its own cadence.
        self._poll_seconds = poll_seconds
        # No manager wired records nothing, which is what the unit suite runs on.
        self._metrics = metrics or HuntRunnerMetrics()
        self._failures = failures if failures is not None else HuntFailures()
        self._failures.retain(specs)
        worker.retain(set(specs) | unread_of(specs))
        # The hunt the next tick starts at, so those a full cap left out go first next time.
        self.next_hunt = ""

    def _already_run(self, hunt_id: str, fire: int) -> bool:
        """Whether the watermark has reached *fire*, so that fire's window is committed."""
        watermark = self._coord.get_watermark(hunt_id)
        return watermark is not None and watermark >= fire

    def _fire_for(
        self, spec: HuntSpec, now: int, requested: dict[str, int], offsets: dict[str, int]
    ) -> int | None:
        """The fire this tick should run for the hunt, or None if there is nothing.

        The schedule first: the latest fire at or before now, unless the watermark
        says it is already done. Failing that, an operator's run-now, which is just
        a fire the API wrote down. Both go through the same claim, so a requested
        run cannot double-run one already in flight.

        A hunt that is behind takes one interval, then twice as many after each fire that
        completes, up to :data:`CATCH_UP_SECONDS` or two intervals where that is longer. A
        fire that fails takes it back to one, so an outage never leaves a window too long for
        one statement. A hunt with no watermark has its first fire pinned here, before
        anything can hold it.
        """
        fire = latest_fire(
            spec.hunt_id,
            spec.interval_seconds,
            now,
            self._phase_fraction,
            offsets.get(spec.hunt_id),
        )
        position = self._coord.get_watermark(spec.hunt_id)
        if position is None:
            position = self._coord.pin_first_fire(spec.hunt_id, fire) - spec.interval_seconds
        if position >= fire:
            return requested.get(spec.hunt_id)
        most = max(2, CATCH_UP_SECONDS // spec.interval_seconds)
        intervals = min(most, 2 ** self._failures.completed.get(spec.hunt_id, 0))
        return min(fire, position + intervals * spec.interval_seconds)

    def _learned_offsets(self, smoother: PhaseSmoother | None) -> dict[str, int]:
        """The offsets ``hunt_schedule`` holds for these specs, or none on the simple schedule.

        A failed read costs this tick the learned offsets, not its runs: the hunts
        fire on their hash offsets, which is what KEDA counts them against until the
        table is readable again.
        """
        if smoother is None:
            return {}
        try:
            return learned_offsets(self._coord.schedule_offsets(), self._specs)
        except Exception as exc:
            logger.warning(
                "hunt schedule offsets unreadable; firing on hash offsets", error=str(exc)
            )
            return {}

    def _auto_disabled(self) -> dict[str, str]:
        """Hunts to skip this tick: every auto-disable in hunt_state, else the ones this runner stopped.

        The table is the truth, since the API clears an auto-disable there. A failed
        read falls back to this runner's own record rather than firing a stopped hunt.
        """
        try:
            self._stopped = self._coord.auto_disabled_hunts()
        except Exception as exc:
            logger.warning(
                "auto-disabled hunts unreadable; using this runner's record", error=str(exc)
            )
        unrecorded = self._failures.unrecorded_stops
        for hunt_id, (reason, at) in list(unrecorded.items()):
            try:
                cleared = self._coord.stop_cleared_at(hunt_id)
                # A clear newer than the stop means an operator has re-enabled the hunt since.
                lifted = cleared is not None and cleared > at
                if not lifted:
                    self._coord.record_auto_disable(hunt_id, reason, at)
            except Exception:
                logger.debug("auto-disable still not recorded", hunt_id=hunt_id)
                continue
            del unrecorded[hunt_id]
            if lifted:
                self._stopped.pop(hunt_id, None)
            else:
                self._stopped[hunt_id] = reason
        return self._stopped | {hunt_id: reason for hunt_id, (reason, _) in unrecorded.items()}

    def _record_failure(
        self,
        spec: HuntSpec,
        fire: int,
        exc: BaseException,
        duration_s: float,
        *,
        run_now: bool,
        stopped: str | None,
    ) -> None:
        """Store a fire that raised, with the alert it owes, unless the worker finished it.

        The hunt is still held, so the row is never a later runner's.
        A notifier that fails after the statements committed must not replace that
        completed row with a failure, nor may one that lost its lease replace a peer's.
        An alert that no row takes is sent from here. A failed run-now stays queued.
        Recording itself must not escape the tick.
        """
        hunt_id = spec.hunt_id
        alert = self._worker.failed_alert(spec, stopped)
        if not (self._worker.fire_recorded(hunt_id, fire) or isinstance(exc, LeaseLostError)):
            # The executions list shows this. HuntFailures.failed logs the error's own text.
            text = caller_message(exc) or type(exc).__name__
            try:
                with self._worker.alert_turn(hunt_id, fire):
                    joined = alert and self._worker.joined_alert(spec, fire, alert)
                    self._coord.check_lease(hunt_id)
                    self._coord.record_run(
                        hunt_id,
                        fire,
                        0,
                        status="failed",
                        error=text,
                        duration_ms=duration_s * 1000,
                        run_now=run_now,
                        alert=joined,
                    )
                self._worker.alert_kept(hunt_id)
                return
            except Exception as record_exc:
                logger.warning(
                    "hunt execution was not recorded", hunt_id=hunt_id, error=str(record_exc)
                )
        if alert:
            self._worker.send_unrecorded(spec, alert)

    def _auto_disable(self, spec: HuntSpec, reason: str, now: int) -> None:
        """Stop a hunt that kept tripping a resource limit: record and count it.

        A query that busts the memory limit on its own fails at 3am too, and each
        retry fails whatever else is allocating, so the hunt stops until an operator
        re-enables it through the API.
        """
        self._stopped[spec.hunt_id] = reason
        logger.error(
            "hunt auto-disabled after repeated resource-limit failures",
            hunt_id=spec.hunt_id,
            reason=reason,
            clear=f"PUT /api/v1/hunts/{spec.hunt_id} with enabled true",
        )
        try:
            self._coord.record_auto_disable(spec.hunt_id, reason, now)
        except Exception as exc:
            self._failures.unrecorded_stops[spec.hunt_id] = (reason, now)
            logger.error(
                "auto-disable not recorded; this runner skips the hunt anyway",
                hunt_id=spec.hunt_id,
                error=str(exc),
            )
        self._metrics.auto_disabled(spec.hunt_id, reason=reason)

    def _smooth(self, smoother: PhaseSmoother | None, now: int) -> None:
        """Run the smoother's cycle if one is due. A failed cycle costs nothing but the cycle."""
        if smoother is None:
            return
        try:
            smoother.maybe_cycle(now, self._specs)
        except Exception as exc:
            logger.warning("hunt smoothing cycle failed; offsets left as they are", error=str(exc))

    def _beat(self, now: int) -> None:
        """Say this runner is alive. A failed beat costs visibility. A lost tick costs runs."""
        try:
            self._coord.heartbeat(now, self._poll_seconds)
        except Exception as exc:
            logger.warning(f"hunt runner heartbeat failed at {now}: {exc}")

    def _report_backlog(self) -> None:
        """Publish the due-and-unclaimed count, off the SAME query KEDA scales on.

        Only when a backend is wired: it is another ClickHouse round trip per tick,
        so a deployment that reads no metrics does not pay for it. A failed read
        costs the gauge, not the tick's runs.
        """
        if not self._metrics.enabled:
            return
        try:
            self._metrics.backlog(self._coord.backlog_count())
        except Exception as exc:
            logger.warning("hunt backlog gauge unavailable", error=str(exc))

    def _claim_due(
        self, spec: HuntSpec, now: int, requested: dict[str, int], offsets: dict[str, int]
    ) -> int | None:
        """Claim the fire this tick should run for the hunt, or return None to leave it."""
        fire = self._fire_for(spec, now, requested, offsets)
        if fire is None:
            return None
        if self._failures.held(spec.hunt_id, now, requested.get(spec.hunt_id)):
            self._metrics.fire_held(spec.hunt_id)
            return None
        if self._worker.hold_for_safe_horizon(spec, fire):
            # Still due, so the next poll checks the horizon again: no claim, no back-off.
            return None
        # The lease is timed from now, not the tick's start: earlier hunts in this
        # tick may have run for minutes, and a lease dated then is already short.
        lease = self._coord.current_lease(spec.hunt_id)
        if lease is not None and lease.lease_until > self._coord.now():
            # still running from a prior fire -> defer, NEVER double-run
            self._coord.record_overrun(spec.hunt_id)
            self._metrics.overrun(spec.hunt_id)
            return None
        claimed = self._coord.try_claim(spec.hunt_id, fire)
        try:
            already_run = claimed and self._already_run(spec.hunt_id, fire)
        except ClickHouseError:
            self._coord.give_back(spec.hunt_id, fire)
            raise
        if already_run:
            # A peer ran and released this fire after the watermark read above.
            self._metrics.claim_already_run(spec.hunt_id)
            self._coord.give_back(spec.hunt_id, fire)
            return None
        self._metrics.claim(spec.hunt_id, won=claimed)
        # Unclaimed, another worker has it, or our claim landed too late and was dropped.
        return fire if claimed else None

    def _run_fire(self, spec: HuntSpec, fire: int, now: int, requested: int | None) -> bool:
        """Run a claimed fire, record its failure under that claim, and say if it completed.

        One hunt's failure must not end the tick: the others are still due, and the
        daemon loop above it would exit on an escaping exception.
        """
        hunt_id = spec.hunt_id
        began = time.monotonic()
        with ExitStack() as claim:
            renewing = False
            try:
                claim.enter_context(self._coord.held(hunt_id, fire))
                renewing = True
                self._worker.run(spec, fire)
            except Exception as raised:
                exc = raised
                self._failures.completed.pop(hunt_id, None)
                try:
                    self._coord.check_lease(hunt_id)
                except LeaseLostError as lost:
                    exc = lost
                took = time.monotonic() - began
                self._metrics.run_failed(hunt_id, duration_seconds=took)
                self._metrics.fire_failed(hunt_id, reason=failure_reason(exc))
                self._failures.failed(hunt_id, fire, now, exc, requested=requested)
                reason = self._failures.limit_tripped(hunt_id, now, exc)
                self._record_failure(
                    spec, fire, exc, took, run_now=requested == fire, stopped=reason
                )
                if reason is not None:
                    self._auto_disable(spec, reason, now)
                if not renewing:
                    self._coord.give_back(hunt_id, fire)
                return False
        self._metrics.run_completed(hunt_id, duration_seconds=time.monotonic() - began)
        self._failures.succeeded(hunt_id, fire, now)
        completed = self._failures.completed
        completed[hunt_id] = min(completed.get(hunt_id, 0) + 1, 16)
        return True

    def tick(self, now: int) -> int:
        """One cycle: claim + run every due hunt (never double-run), up to the cap.

        The heartbeat goes first so a runner with nothing due still reads as alive.
        Every run counts against the cap, failed or not, and a tick the cap cuts short
        hands the next one the hunts it did not reach, so none is left out tick after tick.

        Returns the number of runs executed this tick.
        """
        tick_began = time.monotonic()
        self._beat(now)
        self._report_backlog()
        running = self._coord.active_count(now)
        # Read every outstanding run-now once per tick, not once per hunt.
        requested = self._coord.pending_runs(now)
        smoother = self._leveller()
        offsets = self._learned_offsets(smoother)
        disabled = self._auto_disabled()
        executed = 0
        started = 0
        specs = list(self._specs.values())
        first = next((n for n, spec in enumerate(specs) if spec.hunt_id == self.next_hunt), 0)
        for spec in specs[first:] + specs[:first]:
            if running + started >= self._cap:
                self.next_hunt = spec.hunt_id
                break  # global cap protects ClickHouse, lateness surfaces as overload
            if spec.hunt_id in disabled:
                continue
            try:
                fire = self._claim_due(spec, now, requested, offsets)
            except ClickHouseError as exc:
                if not is_quorum_refusal(exc):
                    raise
                logger.warning(
                    "hunt left for the next tick: ClickHouse has no quorum",
                    hunt_id=spec.hunt_id,
                    error=str(exc),
                )
                continue
            if fire is None:
                continue
            started += 1
            if self._run_fire(spec, fire, now, requested.get(spec.hunt_id)):
                executed += 1
        self._worker.retry_alerts()
        self._smooth(smoother, now)
        self._metrics.tick_completed(time.monotonic() - tick_began)
        return executed
