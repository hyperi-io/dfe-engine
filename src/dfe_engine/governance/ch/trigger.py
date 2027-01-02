#  Project:      dfe-engine
#  File:         governance/ch/trigger.py
#  Purpose:      Run the CH RBAC reconcile off the request, and retry one that failed
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Reconcile ClickHouse RBAC in the background: after a change, and after a failure.

The reconcile mints the org's pinned ClickHouse user, each group's user and the
service users the engine's workers connect as. A write asks for a run here and
returns at once: the run happens on a background thread, one at a time, with a
burst of writes folded into one run.

A run that raises -- ClickHouse unreachable, say -- or leaves a statement failed
is logged, counted, and run again after a capped, jittered back-off until one
applies everything: a refused GRANT is an app that cannot connect. Startup hands
its own first run here too, so a boot that found ClickHouse down still provisions
the service users once ClickHouse is back, without a restart. A clean reconcile
some other way, the governance endpoint, stops the retry. The engine stays Ready
throughout, so ``ch_rbac_reconcile_unconverged`` is where a run that has not got
through shows.
"""

import asyncio
import threading
from collections.abc import Callable, Sequence
from typing import Any, Literal, Protocol

from scalo.logger import logger

from dfe_engine.backoff import jittered

from .reconciler import ReconcileResult

RECONCILES = "ch_rbac_reconciles_total"
RETRIES = "ch_rbac_reconcile_retries_total"
UNCONVERGED = "ch_rbac_reconcile_unconverged"
PROJECTION_SKIPS = "ch_rbac_projection_skips_total"

# The worker thread's name, which a test reads to see whether one is still running.
WORKER_THREAD_NAME = "ch-rbac-reconcile"

ReconcileOutcome = Literal["ok", "partial", "failed"]
"""How a reconcile ended.

- ``ok``: every statement applied.
- ``partial``: it ran and at least one statement failed. The rest applied, and it
  runs again after a back-off.
- ``failed``: it raised -- ClickHouse unreachable, say -- and runs again after a back-off.
"""

ReconcileKind = Literal[
    "rbac",
    "service_roles",
    "retention",
    "merged_deploys",
    "secret_mirrors",
    "source_views",
    "saved_objects",
    "feeds",
]
"""Which reconcile a trigger runs: the full RBAC set, the service roles alone, the default TTL, what main holds and this engine has not applied, the deployed sources' views, the mirror Secrets a refused write left stale, the saved objects of deleted orgs and groups, or the rules generated from feeds."""

# Long enough to fold the writes of one request and a UI saving several records
# into one run, short beside the run itself.
SETTLE_SECONDS = 1.0

# A ClickHouse restart is usually back within this, so the first retry catches it.
RETRY_INITIAL_SECONDS = 5.0

# Doubling stops here, so a ClickHouse back from a long outage is reconciled within
# five minutes and a dead one costs one failed run in that time.
RETRY_MAX_SECONDS = 300.0

# Another engine can write an org while a run here reads the old one, and that write asks nothing of this engine.
RBAC_PASS_SECONDS = 3600.0

# Past this many doublings every wait is the maximum, and the power stays a small number.
_MAX_DOUBLINGS = 32

_DESCRIBED: dict[str, str] = {
    "rbac": "CH RBAC",
    "service_roles": "CH service-role",
    "retention": "default TTL",
    "merged_deploys": "source and pack",
    "secret_mirrors": "mirror Secret",
    "source_views": "source view",
    "saved_objects": "deleted record",
    "feeds": "generated rule",
}


class Reconciled(Protocol):
    """What a run returns. A run that lists errors did not get through, and is run again."""

    @property
    def errors(self) -> Sequence[str]:
        """One entry for each statement or table the run could not apply."""
        ...


class ReconcileMetrics:
    """The trigger's instruments, or a no-op set when no backend is wired.

    Args:
        manager: a scalo ``MetricsManager`` (anything exposing ``counter``). ``None``
            means no backend, and every record method returns without doing anything.
    """

    def __init__(self, manager: Any | None = None) -> None:
        self._manager = manager
        if manager is None:
            return
        self._reconciles = manager.counter(
            RECONCILES,
            "Reconciles the engine ran, at startup and in the background, by which reconcile and how it ended",
            ["reconcile", "outcome"],
        )
        self._retries = manager.counter(
            RETRIES,
            "Reconciles run again because the one before did not get through, by which reconcile",
            ["reconcile"],
        )
        self._unconverged = manager.gauge(
            UNCONVERGED,
            "1 while the last run of a reconcile raised or left something unapplied, 0 once one applied everything",
            ["reconcile"],
        )

    def reconcile(self, reconcile: ReconcileKind, outcome: ReconcileOutcome) -> None:
        """Record how one run of ``reconcile`` ended."""
        if self._manager is None:
            return
        self._reconciles.labels(reconcile=reconcile, outcome=outcome).inc()

    def converged(self, reconcile: ReconcileKind, *, converged: bool) -> None:
        """Record whether the last run of ``reconcile`` applied every statement."""
        if self._manager is None:
            return
        self._unconverged.labels(reconcile=reconcile).set(0 if converged else 1)

    def retry(self, reconcile: ReconcileKind) -> None:
        """Record a run started because the previous one did not get through."""
        if self._manager is None:
            return
        self._retries.labels(reconcile=reconcile).inc()


class ProjectionSkips:
    """Counts each reconcile that left the dfe_meta projection unwritten, and logs the first of a run.

    One per app, so the background trigger and the governance endpoint share the
    count and the log line.

    Args:
        manager: a scalo ``MetricsManager`` (anything exposing ``counter``). ``None``
            means no backend, and nothing is counted.
    """

    def __init__(self, manager: Any | None = None) -> None:
        """Register the counter on *manager*, or nothing when there is none."""
        self._manager = manager
        self._lock = threading.Lock()
        # A skip has been logged and no reconcile has written the projection since.
        self._logged = False
        if manager is None:
            return
        self._skips = manager.counter(
            PROJECTION_SKIPS,
            "CH RBAC reconciles that left the dfe_meta projection unwritten because its tables were not on the server",
        )

    def note(self, result: ReconcileResult) -> None:
        """Count a reconcile that skipped the projection, and log the first of a run of them."""
        with self._lock:
            if not result.projection_missing:
                self._logged = False
                return
            first = not self._logged
            self._logged = True
        if self._manager is not None:
            self._skips.inc()
        if first:
            logger.warning(
                "CH RBAC projection left unwritten until the schema phase creates its tables",
                missing=result.projection_missing,
            )


class ReconcileTrigger:
    """Run a reconcile off the request that asked for it, one at a time.

    :meth:`request` returns at once. The run starts ``settle_seconds`` later, so the
    writes of one burst land in one run. A request that arrives while a run is in
    flight gets exactly one more run after it, because that run may have read the
    stores before the write landed.

    A run that raises or leaves a statement failed is run again after
    ``retry_initial_seconds``, doubling up to ``retry_max_seconds`` and jittered
    within the upper half of each wait, until one applies everything: the change it
    carried is still unapplied, and nothing else would ask again.

    Args:
        run: the reconcile, returning what it did. It runs on the trigger's thread.
        metrics: where each run's outcome, and each retry, is counted.
        reconcile: which reconcile ``run`` is, for the metrics and the logs.
        settle_seconds: how long a run waits for the rest of a burst.
        retry_initial_seconds: the wait before the first retry of a failed run.
        retry_max_seconds: the longest wait between retries.
    """

    def __init__(
        self,
        run: Callable[[], Reconciled],
        *,
        metrics: ReconcileMetrics | None = None,
        reconcile: ReconcileKind = "rbac",
        settle_seconds: float = SETTLE_SECONDS,
        retry_initial_seconds: float = RETRY_INITIAL_SECONDS,
        retry_max_seconds: float = RETRY_MAX_SECONDS,
    ) -> None:
        self._run = run
        self._metrics = metrics or ReconcileMetrics()
        self._reconcile: ReconcileKind = reconcile
        self._what = _DESCRIBED[reconcile]
        self._settle = settle_seconds
        self._retry_initial = retry_initial_seconds
        self._retry_max = retry_max_seconds
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        # Set by close(): no run starts after it, and a settling one stands down.
        self._closed = threading.Event()
        # Cuts a wait short: close(), or a reconcile that got through elsewhere.
        self._wake = threading.Event()
        # Runs in a row that did not get through, which sets the next wait.
        self._failures = 0
        # A change landed that no run has read yet.
        self._pending = False
        # The last run did not get through and has not been run again.
        self._retry_pending = False
        # The worker thread is alive, settling or running.
        self._active = False
        # The worker is waiting out a back-off, which a new request cuts short.
        self._backing_off = False

    def request(self) -> None:
        """Ask for a reconcile. Never raises and never waits for one."""
        with self._lock:
            if self._closed.is_set():
                return
            self._pending = True
            if self._active:
                if self._backing_off:
                    self._failures = 0
                    self._wake.set()
                return
            self._active = True
            self._wake.clear()
        self._start(self._settle)

    def run_now(self) -> bool:
        """Run one reconcile on this thread, and retry it in the background if it did not get through.

        Startup calls this before anything else can request a run, so a healthy boot
        has its users before readiness. While a background run is in flight it asks
        for one more instead.

        Returns:
            Whether the run applied every statement.
        """
        with self._lock:
            busy = self._active or self._closed.is_set()
        if busy:
            self.request()
            return False
        if self._run_once(failures=0):
            return True
        self.retry()
        return False

    def retry(self) -> None:
        """Run again after the first back-off, for a reconcile that did not get through. Never waits."""
        with self._lock:
            if self._closed.is_set():
                return
            self._failures = max(self._failures, 1)
            self._retry_pending = True
            if self._active:
                return
            self._active = True
            self._wake.clear()
            self._backing_off = True
            wait = self._backoff(self._failures)
        self._start(wait)

    def succeeded(self) -> None:
        """Stand down a retry: a reconcile that ran outside the trigger applied everything.

        A change that arrived since still gets its run.
        """
        with self._lock:
            self._failures = 0
            self._retry_pending = False
        self._metrics.converged(self._reconcile, converged=True)
        self._wake.set()

    def wait_idle(self, timeout: float) -> bool:
        """Wait until no reconcile is settling or running. Returns whether that happened."""
        with self._idle:
            return self._idle.wait_for(lambda: not self._active, timeout)

    def close(self, timeout: float) -> bool:
        """Start no more runs and wait for one in flight. Returns whether it finished.

        A run reads the org and group stores, so the app closes this before it closes
        them. Startup reconciles everything again, so a run dropped here is not lost.
        """
        self._closed.set()
        self._wake.set()
        with self._lock:
            self._pending = False
            self._retry_pending = False
        return self.wait_idle(timeout)

    def _start(self, wait: float) -> None:
        """Start the worker, which first waits ``wait``. The caller has set ``_active``."""
        try:
            threading.Thread(
                target=self._work, args=(wait,), name=WORKER_THREAD_NAME, daemon=True
            ).start()
        except RuntimeError as exc:
            with self._lock:
                self._active = False
                self._idle.notify_all()
            self._metrics.reconcile(self._reconcile, "failed")
            logger.error(
                f"{self._what} reconcile could not start; the next change retries it",
                error=str(exc),
            )

    def _backoff(self, failures: int) -> float:
        """The jittered wait after ``failures`` runs in a row that did not get through."""
        doublings = min(failures - 1, _MAX_DOUBLINGS)
        nominal = min(self._retry_initial * 2**doublings, self._retry_max)
        return jittered(nominal)

    def _work(self, wait: float) -> None:
        """Wait, run while changes keep arriving or a run keeps failing, then stand down."""
        while True:
            if not self._closed.is_set():
                self._wake.wait(wait)
            with self._lock:
                self._backing_off = False
                # Cleared under the lock, so a request from here on is seen by the next wait.
                self._wake.clear()
                due = self._pending or self._retry_pending
                if not due or self._closed.is_set():
                    self._pending = False
                    self._retry_pending = False
                    self._active = False
                    self._idle.notify_all()
                    return
                self._pending = False
                self._retry_pending = False
                failures = self._failures
            if failures:
                self._metrics.retry(self._reconcile)
            if self._run_once(failures=failures):
                with self._lock:
                    self._failures = 0
                wait = self._settle
                continue
            with self._lock:
                self._failures += 1
                self._retry_pending = True
                # A change that landed during the run is applied now, not after the back-off.
                if self._pending:
                    wait = self._settle
                else:
                    wait = self._backoff(self._failures)
                    self._backing_off = True

    def _run_once(self, *, failures: int) -> bool:
        """Run one reconcile and count how it ended. Returns False unless it applied everything.

        Args:
            failures: runs in a row that did not get through before this one, for the log line.
        """
        try:
            result = self._run()
        except Exception as exc:
            self._metrics.reconcile(self._reconcile, "failed")
            self._metrics.converged(self._reconcile, converged=False)
            if failures == 0:
                logger.exception(f"{self._what} reconcile failed; retrying with back-off")
            else:
                logger.warning(
                    f"{self._what} reconcile still failing",
                    failures=failures + 1,
                    error=str(exc),
                )
            return False
        if result.errors:
            self._metrics.reconcile(self._reconcile, "partial")
            self._metrics.converged(self._reconcile, converged=False)
            # Each error names its statement up to any password hash, never ClickHouse's text.
            logger.warning(
                f"{self._what} reconcile left statements failed, retrying with back-off",
                failures=failures + 1,
                failed_statements=len(result.errors),
                errors=result.errors,
            )
            return False
        self._metrics.reconcile(self._reconcile, "ok")
        self._metrics.converged(self._reconcile, converged=True)
        if failures:
            logger.info(f"{self._what} reconcile got through", failed_attempts=failures)
        return True


async def request_every(trigger: ReconcileTrigger, seconds: float, *, now: bool = True) -> None:
    """Ask *trigger* for a run every *seconds* until cancelled, and for one at once if *now*."""
    if not now:
        await asyncio.sleep(seconds)
    while True:
        trigger.request()
        await asyncio.sleep(seconds)


def request_ch_rbac_reconcile(state: Any) -> None:
    """Ask the app's trigger for a reconcile. A no-op where tenant isolation is off.

    Args:
        state: the FastAPI ``app.state`` the lifespan put the trigger on.
    """
    trigger = getattr(state, "ch_rbac_reconcile", None)
    if trigger is not None:
        trigger.request()


# Where the lifespan puts the trigger: the full reconcile, or the service roles alone.
TRIGGER_ATTRIBUTES = ("ch_rbac_reconcile", "ch_service_role_reconcile")


def note_ch_projection(state: Any, result: ReconcileResult) -> None:
    """Count and log a full reconcile that left the projection unwritten, if the app counts them.

    Args:
        state: the FastAPI ``app.state`` ``create_app`` put the skip counter on.
        result: what the full reconcile did.
    """
    skips = getattr(state, "ch_projection_skips", None)
    if skips is not None:
        skips.note(result)


def note_ch_rbac_reconciled(state: Any) -> None:
    """Tell the app's trigger a full reconcile got through, so any retry stands down.

    Args:
        state: the FastAPI ``app.state`` the lifespan put the trigger on.
    """
    for attribute in TRIGGER_ATTRIBUTES:
        trigger = getattr(state, attribute, None)
        if trigger is not None:
            trigger.succeeded()


__all__ = [
    "PROJECTION_SKIPS",
    "RECONCILES",
    "RETRIES",
    "RETRY_INITIAL_SECONDS",
    "RETRY_MAX_SECONDS",
    "SETTLE_SECONDS",
    "TRIGGER_ATTRIBUTES",
    "UNCONVERGED",
    "WORKER_THREAD_NAME",
    "ProjectionSkips",
    "ReconcileKind",
    "Reconciled",
    "ReconcileMetrics",
    "ReconcileOutcome",
    "ReconcileTrigger",
    "note_ch_projection",
    "note_ch_rbac_reconciled",
    "request_ch_rbac_reconcile",
]
