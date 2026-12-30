#  Project:      dfe-engine
#  File:         hunts/ch_coordinator.py
#  Purpose:      ClickHouse-backed hunt coordination (lease + watermark + state)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""ClickHouse coordination for the hunt runner - the ONLY operational store.

ARCHITECTURE principle: ClickHouse is DFE's single operational store, so the hunt
runner keeps its transient coordination state in three small tables in the data
database (settings.clickhouse.effective_data_database), NOT in Postgres. That
removes the PG dependency which would otherwise make hunts mission-critical on a
convenience store, and keeps the runner working on a non-k8s single deploy
(dfe-docker) where the only thing guaranteed present is ClickHouse.

CH has no row locks / SELECT ... FOR UPDATE, so the per-hunt claim follows the
shared lease discipline (:mod:`dfe_engine.clickhouse.lease`): read the hunt free,
insert a claim, wait a settle, and keep the claim only if it landed within that
settle and is still the latest row. Lease writes reach a majority of replicas and
lease reads go through ``FINAL`` on a replica holding them all, so every worker names
the same winner, before and after a merge. Exclusion has to hold, because no INSERT
... SELECT is deduplicated on 26.3 and a window run twice writes its rows twice.

hunt_lease keeps one row per hunt, so a later row can hide a holder. Each claim also
writes a marker under ``<hunt_id>#claim/<owner>``, which no other worker's row
collapses into, and a live marker blocks every other worker's claim.

A claim that misses has its marker ended and its row left in place, never released,
since that row can sit over a rival that stood. A row whose marker has ended holds
nothing, so the next poll by any worker can claim the hunt unless a rival's live
marker still holds it.

A claimed run is held under :meth:`ChCoordinator.held`, which renews the lease on its
own thread every third of the lease, so a run longer than the lease stays held while
its renewals land. A renewal lands only while this worker's marker for that fire
has more than a settle and a quorum wait left on the server's clock, and a release
frees the hunt only while this worker's row for that fire is the newest. So an owner
whose lease ran out cannot extend or free the lease a successor took.

The run asks :meth:`ChCoordinator.check_lease` before each write, and stops once its
renewals have stopped landing for so long that a peer may claim the hunt. A write
already sent isn't fenced. The renewals share the runner's client, which must therefore
not use a ClickHouse session.

The watermark is written and read as the lease is, so a replica that lacks one can't
make an old hunt look new. It gives crash-safe incremental resume, and hunt_state carries the
too_aggressive / overrun signal for the UI.

Tables (all ReplacingMergeTree, the first three bounded to ~1 row/hunt after merge):
  hunt_lease     - who holds a hunt now, until when (mutual exclusion + cap input),
                   plus one marker row per hunt and claiming worker
  hunt_watermark - last committed window end per hunt (incremental resume)
  hunt_state     - overrun_count / too_aggressive (UI signal)
  hunt_run       - one row per FIRE: an operator's run-now request, then what that
                   run wrote and what became of its alert. Keyed by (hunt_id, fire),
                   so it is the run history the API reads rather than a single
                   current row.
  hunt_runner_heartbeat - one row per RUNNER: the last tick it started. A lease is
                   held only while a hunt executes, so this is the only thing that
                   says an idle runner is alive.
"""

import math
import threading
import time
from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from scalo.logger import logger

from dfe_engine.clickhouse.inserts import keep_identical_rows, written_rows
from dfe_engine.clickhouse.lease import (
    QUORUM_TIMEOUT_MS,
    READ_SETTINGS,
    SETTLE_SECONDS,
    SlowClaimError,
    is_quorum_refusal,
    settle_claim,
    write_settings,
)
from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.hunts.rule_batches import HuntFaultError
from dfe_engine.hunts.run_alert import AlertStatus, RunAlert
from dfe_engine.hunts.schedule import due_count, read_schedule
from dfe_engine.schema.require import require_columns, require_objects

_QUORUM_WAITS = (0.25, 0.5, 1.0, 2.0)
"""Seconds between tries of a write or read ClickHouse turns away for want of a quorum."""

# The hunt_watermark mark holding the fire a hunt first came due for.
FIRST_FIRE = "first_fire"

# In 2100, so an earlier fire has a later version, and any of them a later one than now.
_FIRST_FIRE_VERSIONS = 4_102_444_800

_LEASE_COLUMNS = ["hunt_id", "owner", "fire", "lease_until"]

# A hunt id never holds "#", so a marker's key never names a hunt.
_MARKER = "#claim/"

# A retry of a hunt's alerts is claimed as ``<hunt_id>#alert``, so it holds up no fire.
ALERT_MARK = "#alert"

# The coordination objects this worker reads and writes, by manifest id. The
# engine's schema phase creates them. Nothing here does.
_COORDINATION_IDS = (
    "data.hunt_lease",
    "data.hunt_watermark",
    "data.hunt_state",
    "data.hunt_schedule",
    "data.hunt_run",
    "data.hunt_runner_heartbeat",
    "data.schema_lock",
)


@dataclass(frozen=True, slots=True)
class Lease:
    """The current lease on a hunt (the deterministic latest claim wins)."""

    hunt_id: str
    owner: str
    fire: int
    lease_until: int


@dataclass(frozen=True, slots=True)
class HuntStateRow:
    """Persisted UI signal for a hunt: overrun count and too-aggressive.

    Attributes:
        hunt_id: The hunt.
        overrun_count: Fires deferred because the previous one still ran.
        too_aggressive: Whether the schedule is tighter than the hunt keeps up with.
    """

    hunt_id: str
    overrun_count: int
    too_aggressive: bool


@dataclass(frozen=True, slots=True)
class OwedAlert:
    """A waiting alert that is due: whose fire it is, and the destinations owed it."""

    hunt_id: str
    fire: int
    names: tuple[str, ...]
    since: int


_STATE_COLUMNS = [
    "hunt_id",
    "overrun_count",
    "too_aggressive",
    "auto_disabled_at",
    "auto_disabled_reason",
]

# What a finished fire stores, declared on hunt_run 1.1.0.
_RUN_COLUMNS = [
    "hunt_id",
    "fire",
    "status",
    "rows_written",
    "error",
    "duration_ms",
    "cost_window_minutes",
    "cost_estimate",
]
# What became of the fire's alert, declared on hunt_run 1.2.0.
_ALERT_COLUMNS = ["alert_status", "alert_tries", "alert_error", "alert_owed"]
_ERROR_LIMIT = 2000

# The alert a fire's row still waits on, read out of the row a new one replaces.
_KEPT_ALERT = ", ".join(
    f"anyIf({column}, alert_status = {{waiting:String}})" for column in _ALERT_COLUMNS
)

# On ClickHouse's clock, as the KEDA query is, so no runner's clock disagrees with it.
_DUE = "JSONExtractInt(alert_owed, 'next_try') <= toInt64(now())"


def pending_runs_sql(qdb: str) -> str:
    """Each run-now still to serve, as ``hunt_id, fire``, bound on ``{now:Int64}``.

    A request whose fire the watermark has passed is served, by that fire or a later
    one, so it is not pending. The runner and the run status read the same rows.

    Args:
        qdb: The quoted data database.
    """
    return (
        "SELECT r.hunt_id AS hunt_id, r.fire AS fire FROM ("  # noqa: S608 - quoted configured database, values bound
        "SELECT hunt_id, fire FROM ("
        "SELECT hunt_id, fire, argMax(status, updated) AS status "
        f"FROM {qdb}.hunt_run GROUP BY hunt_id, fire) WHERE status = 'requested'"
        ") r LEFT JOIN (SELECT hunt_id, argMax(watermark, updated) AS wm "
        f"FROM {qdb}.hunt_watermark GROUP BY hunt_id) w USING (hunt_id) "
        "WHERE r.fire <= {now:Int64} AND coalesce(w.wm, 0) < r.fire"
    )


# The runner's stop on a hunt is its own hunt_state row, keyed ``<hunt_id>#stopped``, so
# the counter row's read-then-write never carries it and no overrun can overwrite it.
STOP_MARK = "#stopped"

# Joins a hunt and one of its rules in a key. Neither name can hold a colon.
RULE_MARK = "::"


class LeaseLostError(HuntFaultError):
    """A fire stopped because another runner may have its hunt."""


class ChCoordinator:
    """Hunt coordination in ClickHouse: lease (claim), watermark, and state.

    Args:
        ch: a clickhouse-connect client.
        database: the data database (settings.clickhouse.effective_data_database).
            NEVER hardcode 'dfe' here - the caller passes the resolved name.
        worker_id: this worker's stable id, used as the lease owner.
        lease_seconds: how long a claim is held before it becomes reclaimable.
        settle_seconds: how soon a claim must land after its free read, and how long
            it waits before the re-read.
        clock: injectable epoch-seconds source (defaults to time.time).
        sleep: injectable sleep for the settle window (defaults to time.sleep).
        monotonic: injectable clock a claim's landing is timed on (defaults to
            time.monotonic).

    Raises:
        ValueError: No database was named, or the lease is too short to renew: a
            renewal comes every third of it and needs a settle and a quorum wait left.
    """

    def __init__(
        self,
        ch: Any,
        database: str,
        *,
        worker_id: str = "worker-0",
        lease_seconds: int = 300,
        settle_seconds: float = SETTLE_SECONDS,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not database:
            raise ValueError("ChCoordinator requires an explicit data database")
        # A renewal held up by its quorum wait must still land before the marker lapses.
        margin = settle_seconds + QUORUM_TIMEOUT_MS / 1000
        if lease_seconds <= 3 * margin:
            raise ValueError(
                f"a {lease_seconds}s hunt lease never renews: renewals come every third of "
                f"it and each needs {margin:g}s left, so it must exceed {3 * margin:g}s"
            )
        self._margin = margin
        self._ch = ch
        self._db = database
        self._qdb = quote_identifier(database)
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._settle = settle_seconds
        self._clock = clock
        self._sleep = sleep
        self._monotonic = monotonic
        self._lease_settings: dict[str, Any] | None = None
        # The first fire of each hunt whose pin hasn't been stored yet.
        self._unpinned: dict[str, int] = {}
        # When a peer may claim each hunt held, on the monotonic clock.
        self._ours_until: dict[str, float] = {}
        # When each hunt's last claim began, which its lease is counted from.
        self._claimed_at: dict[str, float] = {}

    @property
    def worker_id(self) -> str:
        """This worker's lease-owner id."""
        return self._worker_id

    def now(self) -> int:
        """Current epoch seconds (int) from the injected clock."""
        return int(self._clock())

    # ---- schema -------------------------------------------------------

    def ensure_schema(self) -> None:
        """Assert the coordination tables and a run's alert columns exist.

        The engine's schema phase makes them. This worker is a separate pod, and its own
        applier would race an engine replica on ``ALTER TABLE ADD COLUMN``.

        Raises:
            SchemaNotAppliedError: The phase has not converged here.
        """
        require_objects(
            self._ch,
            database=self._db,
            object_ids=_COORDINATION_IDS,
            what="hunt-runner coordination",
        )
        require_columns(
            self._ch,
            database=self._db,
            object_id="data.hunt_run",
            columns=_ALERT_COLUMNS,
            what="hunt-runner alerts",
        )

    # ---- lease (claim) ------------------------------------------------

    def current_lease(self, hunt_id: str) -> Lease | None:
        """The current lease: the hunt's latest row, read through ``FINAL``.

        ``FINAL`` keeps the row a merge keeps, so every reader names the same claim of a
        same-millisecond tie, before and after that merge. A replica missing an
        acknowledged lease write refuses the read rather than answer without it. A row
        whose owner's marker for that fire has ended reads as released, lease_until 0.
        """
        rows = self._ch.query(
            "SELECT l.owner, l.fire, if(m.owner = l.owner AND m.fire = l.fire, "  # noqa: S608 - quoted configured database, values bound
            "least(l.lease_until, m.lease_until), 0) "
            f"FROM (SELECT owner, fire, lease_until FROM {self._qdb}.hunt_lease FINAL "
            "WHERE hunt_id = {h:String}) AS l "
            f"LEFT JOIN (SELECT owner, fire, lease_until FROM {self._qdb}.hunt_lease FINAL "
            "WHERE startsWith(hunt_id, {prefix:String})) AS m ON m.owner = l.owner",
            parameters={"h": hunt_id, "prefix": f"{hunt_id}{_MARKER}"},
            settings=READ_SETTINGS,
        ).result_rows
        if not rows:
            return None
        return Lease(
            hunt_id=hunt_id,
            owner=rows[0][0],
            fire=int(rows[0][1]),
            lease_until=int(rows[0][2]),
        )

    def _lease_writes(self) -> dict[str, Any]:
        """Insert settings for every lease write, read from the server once.

        A re-claim or a release of the same fire repeats an earlier row, and it has to
        land. A Replicated table drops an INSERT VALUES identical to a recent one, and
        an older server (24.8) drops an identical INSERT ... SELECT too. Every write
        also waits for the lease quorum.
        """
        if self._lease_settings is None:
            self._lease_settings = {
                **keep_identical_rows(self._ch),
                **write_settings(self._ch, database=self._db, table="hunt_lease"),
            }
        return self._lease_settings

    def _marker(self, hunt_id: str) -> str:
        """The key of this worker's marker on *hunt_id*."""
        return f"{hunt_id}{_MARKER}{self._worker_id}"

    def _write_lease(self, rows: list[list[Any]]) -> None:
        """Write *rows* to hunt_lease in one insert."""
        self._ch.insert(
            "hunt_lease",
            rows,
            column_names=_LEASE_COLUMNS,
            database=self._db,
            settings=self._lease_writes(),
        )

    def _end_marker(self, hunt_id: str, fire: int) -> None:
        """Mark this worker's claim on *hunt_id* as holding nothing, leaving its row alone."""
        self._write_lease([[self._marker(hunt_id), self._worker_id, fire, 0]])

    def _end_marker_quietly(self, hunt_id: str, fire: int) -> None:
        """End this worker's marker, or log that peers wait out its lease when that write fails."""
        try:
            self._end_marker(hunt_id, fire)
        except Exception as exc:  # the claim is over, so a failed end only delays peers
            logger.warning(
                "hunt claim not marked ended; peers wait out its lease",
                hunt_id=hunt_id,
                fire=fire,
                error=str(exc),
            )

    def _peer_holds(self, hunt_id: str, now: int) -> bool:
        """Whether another worker's marker on *hunt_id* is live at *now*."""
        rows = self._ch.query(
            f"SELECT count() FROM {self._qdb}.hunt_lease FINAL "  # noqa: S608 - quoted configured database, values bound
            "WHERE startsWith(hunt_id, {prefix:String}) AND owner != {o:String} "
            "AND lease_until > {now:Int64}",
            parameters={"prefix": f"{hunt_id}{_MARKER}", "o": self._worker_id, "now": now},
            settings=READ_SETTINGS,
        ).result_rows
        return bool(rows) and int(rows[0][0]) > 0

    def _own_marker(self, hunt_id: str) -> tuple[int, int] | None:
        """This worker's marker on *hunt_id* as ``(fire, lease_until)``, 0 once ended."""
        rows = self._ch.query(
            f"SELECT fire, lease_until FROM {self._qdb}.hunt_lease FINAL "  # noqa: S608 - quoted configured database, values bound
            "WHERE hunt_id = {m:String}",
            parameters={"m": self._marker(hunt_id)},
            settings=READ_SETTINGS,
        ).result_rows
        return (int(rows[0][0]), int(rows[0][1])) if rows else None

    def _latest_is_ours(self, hunt_id: str) -> bool:
        """Whether the hunt's latest row is this worker's."""
        lease = self.current_lease(hunt_id)
        return lease is not None and lease.owner == self._worker_id

    def try_claim(self, hunt_id: str, fire: int, now: int | None = None) -> bool:
        """Claim a hunt for this worker under the shared lease discipline. True if we own it.

        Returns False if another worker holds an active lease (an overrun - the caller
        records it and does NOT run), if we lost the settle race, or if our claim landed
        a settle or more after its free read. That last claim holds nothing once its
        marker has ended, so the next poll claims the hunt again.
        """
        self._claimed_at[hunt_id] = self._monotonic()
        now = self.now() if now is None else now
        # Read once per coordinator, before the clock starts, so it never makes a claim slow.
        self._lease_writes()
        current = self.current_lease(hunt_id)
        if current is not None and current.lease_until > now and current.owner != self._worker_id:
            return False  # someone else is running this hunt -> never double-run
        # Timed from the last free read, the one a rival's claim must have landed after.
        started = self._monotonic()
        if self._peer_holds(hunt_id, now):
            return False
        until = now + self._lease_seconds
        claim = [hunt_id, self._worker_id, fire, until]
        marker = [self._marker(hunt_id), self._worker_id, fire, until]
        try:
            self._write_lease([claim, marker])
        except Exception as exc:
            if is_quorum_refusal(exc):
                self._end_marker_quietly(hunt_id, fire)
            raise
        try:
            return settle_claim(
                started,
                stands=lambda: self._latest_is_ours(hunt_id),
                end=lambda: self._end_marker_quietly(hunt_id, fire),
                settle=self._settle,
                monotonic=self._monotonic,
                sleep=self._sleep,
            )
        except SlowClaimError as exc:
            logger.warning(
                f"hunt claim landed {exc.landed:.3f}s after its free read, too late to stand",
                hunt_id=hunt_id,
                fire=fire,
                landed_seconds=round(exc.landed, 3),
            )
            return False

    def renew(self, hunt_id: str, fire: int, now: int | None = None) -> bool:
        """Extend our claim on *fire* by a full lease from *now* while our marker has time left.

        The check runs on the server's clock when the statement starts, and needs more
        than a settle and a quorum wait left. A renewal delayed in transit, or held up by
        its quorum, cannot land after the marker lapsed and a peer claimed. The claim row
        is written again beside the marker, so it is the latest row once more after a
        missed claim landed over it.

        Returns:
            Whether our marker now carries this renewal. False once it had lapsed, had
            too little left, or had ended, when a peer may hold the hunt.
        """
        now = self.now() if now is None else now
        until = now + self._lease_seconds
        self._ch.command(
            f"INSERT INTO {self._qdb}.hunt_lease (hunt_id, owner, fire, lease_until) "  # noqa: S608 - quoted configured database, values bound
            "SELECT arrayJoin([{h:String}, {m:String}]), {o:String}, {f:Int64}, {u:Int64} "
            f"WHERE (SELECT count() FROM {self._qdb}.hunt_lease FINAL "
            "WHERE hunt_id = {m:String} AND fire = {f:Int64} "
            "AND lease_until > toUnixTimestamp(now64()) + {margin:Float64}) = 1",
            parameters={
                "h": hunt_id,
                "m": self._marker(hunt_id),
                "o": self._worker_id,
                "f": fire,
                "u": until,
                "margin": self._margin,
            },
            settings={**self._lease_writes(), **READ_SETTINGS},
        )
        return self._own_marker(hunt_id) == (fire, until)

    def release(self, hunt_id: str, fire: int) -> None:
        """Free the hunt if our row for *fire* is still the newest, and end our marker for it.

        The check and the insert are one statement, so an owner whose lease ran out and
        was claimed by a peer writes nothing over the peer's lease.
        """
        self._ch.command(
            f"INSERT INTO {self._qdb}.hunt_lease (hunt_id, owner, fire, lease_until) "  # noqa: S608 - quoted configured database, values bound
            "SELECT {h:String}, {o:String}, {f:Int64}, 0 "
            f"WHERE (SELECT count() FROM {self._qdb}.hunt_lease FINAL "
            "WHERE hunt_id = {h:String} AND owner = {o:String} AND fire = {f:Int64}) = 1",
            parameters={"h": hunt_id, "o": self._worker_id, "f": fire},
            settings={**self._lease_writes(), **READ_SETTINGS},
        )
        self._end_marker(hunt_id, fire)

    def give_back(self, hunt_id: str, fire: int) -> None:
        """Release our claim on *fire*, logging a failure rather than raising it.

        Ending the marker frees the hunt by itself, so that is tried once more.
        """
        try:
            self.release(hunt_id, fire)
        except Exception as exc:  # what was done under the claim stands, whatever became of it
            logger.warning("hunt lease release failed", hunt_id=hunt_id, fire=fire, error=str(exc))
            self._end_marker_quietly(hunt_id, fire)

    @contextmanager
    def held(self, hunt_id: str, fire: int) -> Generator[None]:
        """Keep our claim on *fire* live while the body runs, then give it back.

        Renewals run on their own thread every third of the lease, so one statement
        outlasting the lease does not leave the hunt claimable while they land. Once
        they stop landing, :meth:`check_lease` stops the body.

        Raises:
            LeaseLostError: The body failed after the lease ran out.
        """
        claimed = self._claimed_at.pop(hunt_id, None)
        self._ours_until[hunt_id] = self._claimable_after(
            self._monotonic() if claimed is None else claimed
        )
        stop = threading.Event()
        renewer = threading.Thread(
            target=self._keep_renewing,
            args=(hunt_id, fire, stop),
            name=f"hunt-lease-{hunt_id}",
            daemon=True,
        )
        renewer.start()
        try:
            yield
        except Exception:
            self.check_lease(hunt_id)
            raise
        finally:
            stop.set()
            renewer.join()
            del self._ours_until[hunt_id]
            self.give_back(hunt_id, fire)

    def _claimable_after(self, asked: float) -> float:
        """The last moment no peer can hold a hunt whose lease was asked for at *asked*."""
        return asked + self._lease_seconds - self._margin

    def check_lease(self, hunt_id: str) -> None:
        """Raise if a hunt under :meth:`held` may be a peer's by now.

        Raises:
            LeaseLostError: The lease lapsed, or no renewal has landed for as long as it lasts.
        """
        if self._monotonic() >= self._ours_until.get(hunt_id, math.inf):
            raise LeaseLostError(
                "the hunt's lease ran out, so another runner may have it: this fire stops here"
            )

    def _keep_renewing(self, hunt_id: str, fire: int, stop: threading.Event) -> None:
        """Renew until *stop* is set or our marker has lapsed, logging a failing streak once."""
        failing = False
        while not stop.wait(self._lease_seconds / 3):
            asked = self._monotonic()
            try:
                still_ours = self.renew(hunt_id, fire)
            except Exception as exc:  # the run goes on, and the next renewal may land
                if not failing:
                    logger.warning(
                        "hunt lease renewal failed", hunt_id=hunt_id, fire=fire, error=str(exc)
                    )
                failing = True
                continue
            if failing:
                logger.info("hunt lease renewal recovered", hunt_id=hunt_id, fire=fire)
            failing = False
            self._ours_until[hunt_id] = self._claimable_after(asked) if still_ours else -math.inf
            if not still_ours:
                logger.error(
                    "hunt lease lapsed mid-run; another runner may claim the hunt",
                    hunt_id=hunt_id,
                    fire=fire,
                    owner=self._worker_id,
                )
                return

    def active_count(self, now: int | None = None) -> int:
        """Hunts with a live claim marker right now - the input to the global cap.

        A dropped claim's row is not counted, since its ended marker holds nothing, and
        nor is a retry of a hunt's alerts, which runs no query.
        """
        now = self.now() if now is None else now
        rows = self._ch.query(
            "SELECT uniqExact(substring(hunt_id, 1, position(hunt_id, {marker:String}) - 1)) "  # noqa: S608 - quoted configured database, values bound
            f"FROM {self._qdb}.hunt_lease FINAL "
            "WHERE position(hunt_id, {marker:String}) > 0 AND lease_until > {now:Int64} "
            "AND position(hunt_id, {retry:String}) = 0",
            parameters={"now": now, "marker": _MARKER, "retry": f"{ALERT_MARK}{_MARKER}"},
        ).result_rows
        return int(rows[0][0]) if rows else 0

    def backlog_count(self) -> int:
        """Hunts due and unclaimed right now - the same SQL the KEDA shim reads.

        One due-count source of truth: the runner's backlog gauge and the shim's
        scaler answer cannot disagree, because both run ``schedule.due_query``.
        """
        return due_count(self._ch, self._db)

    def schedule_offsets(self) -> dict[str, tuple[int, int]]:
        """Every enabled hunt's ``(interval_seconds, phase_offset)`` from ``hunt_schedule``.

        The offsets KEDA scales on, read by the runner while the auto leveller is on so
        both fire a hunt at the same second.
        """
        return read_schedule(self._ch, self._db)

    # ---- watermark (incremental resume) -------------------------------

    def get_watermark(self, hunt_id: str) -> int | None:
        """Last committed window end for the hunt, or None if never run."""
        rows = self._with_quorum(
            lambda: self._ch.query(
                f"SELECT watermark FROM {self._qdb}.hunt_watermark "  # noqa: S608 - quoted configured database, values bound
                "WHERE hunt_id = {h:String} ORDER BY updated DESC LIMIT 1",
                parameters={"h": hunt_id},
                settings=READ_SETTINGS,
            )
        ).result_rows
        return int(rows[0][0]) if rows else None

    def set_watermark(self, hunt_id: str, watermark: int) -> None:
        """Advance the watermark (called only after the query has committed)."""
        self._insert_kept("hunt_watermark", [[hunt_id, watermark]], ["hunt_id", "watermark"])

    def _insert_kept(self, table: str, rows: list[list[Any]], columns: list[str]) -> None:
        """Insert *rows* as a lease is written, so every later read of them has them."""
        self._with_quorum(
            lambda: self._ch.insert(
                table,
                rows,
                column_names=columns,
                database=self._db,
                settings=self._lease_writes(),
            )
        )

    def _with_quorum[T](self, attempt: Callable[[], T]) -> T:
        """Run *attempt* again for a few seconds while ClickHouse refuses it a quorum.

        It refuses a write outright while another write to the table waits for its own.
        """
        began = self._monotonic()
        for wait in _QUORUM_WAITS:
            try:
                return attempt()
            except Exception as exc:
                if not is_quorum_refusal(exc) or self._monotonic() - began > sum(_QUORUM_WAITS):
                    raise
            self._sleep(wait)
        return attempt()

    def get_safe_horizon_mark(self, hunt_id: str, mark: str) -> int | None:
        """A safe horizon mark for the hunt (``deferred_since`` or ``safe_from``), or None.

        Kept in hunt_watermark under ``<hunt_id>#<mark>``. A hunt id never holds ``#``,
        and every reader of that table looks up a hunt's own id, so a mark is never
        taken for a watermark. 0 is a cleared mark.
        """
        return self.get_watermark(f"{hunt_id}#{mark}") or None

    def set_safe_horizon_mark(self, hunt_id: str, mark: str, value: int) -> None:
        """Set a safe horizon mark for the hunt, or clear it with 0."""
        self.set_watermark(f"{hunt_id}#{mark}", value)

    def pin_first_fire(self, hunt_id: str, fire: int) -> int:
        """The earliest fire the hunt ever came due for, *fire* where none is stored.

        Two runners may each find none before either claims the hunt, so the earliest
        carries the newest version and stands whichever lands last. One that couldn't be
        stored is the fire a later call stores.
        """
        first = self.get_safe_horizon_mark(hunt_id, FIRST_FIRE)
        if first is not None:
            return first
        fire = self._unpinned.setdefault(hunt_id, fire)
        version = datetime.fromtimestamp(_FIRST_FIRE_VERSIONS - fire, tz=UTC)
        self._insert_kept(
            "hunt_watermark",
            [[f"{hunt_id}#{FIRST_FIRE}", fire, version]],
            ["hunt_id", "watermark", "updated"],
        )
        del self._unpinned[hunt_id]
        return fire

    # ---- state (UI overrun signal) ------------------------------------

    def get_state(self, hunt_id: str) -> HuntStateRow | None:
        """The hunt's persisted overrun / too-aggressive signal, if any."""
        rows = self._ch.query(
            f"SELECT overrun_count, too_aggressive FROM {self._qdb}.hunt_state "  # noqa: S608 - quoted configured database, values bound
            "WHERE hunt_id = {h:String} ORDER BY updated DESC LIMIT 1",
            parameters={"h": hunt_id},
        ).result_rows
        if not rows:
            return None
        return HuntStateRow(
            hunt_id=hunt_id, overrun_count=int(rows[0][0]), too_aggressive=bool(rows[0][1])
        )

    def auto_disabled_hunts(self) -> dict[str, str]:
        """Every hunt the runner has stopped, as ``hunt_id -> reason``, read fresh each tick.

        The API clears a stop by writing its marker row with a NULL time, so a
        re-enabled hunt leaves this map on the next read and fires again. argMax skips
        a NULL argument, so the latest row is taken as a tuple, which is never NULL.
        """
        rows = self._ch.query(
            "SELECT k, tupleElement(s, 2) FROM (SELECT hunt_id AS k, "  # noqa: S608 - quoted configured database, values bound
            "argMax((auto_disabled_at, auto_disabled_reason), updated) AS s "
            f"FROM {self._qdb}.hunt_state WHERE endsWith(hunt_id, {{mark:String}}) "
            "GROUP BY hunt_id) WHERE tupleElement(s, 1) IS NOT NULL",
            parameters={"mark": STOP_MARK},
        ).result_rows
        return {str(r[0])[: -len(STOP_MARK)]: str(r[1]) for r in rows}

    def _write_state(self, row: HuntStateRow) -> None:
        """Write the hunt's counter row. The stop lives in its own row, so this never carries it."""
        self._ch.insert(
            "hunt_state",
            [[row.hunt_id, row.overrun_count, 1 if row.too_aggressive else 0, None, ""]],
            column_names=_STATE_COLUMNS,
            database=self._db,
        )

    def record_auto_disable(self, hunt_id: str, reason: str, now: int) -> None:
        """Stop the hunt: write its marker row with when and why. No read, so nothing to race."""
        self._ch.insert(
            "hunt_state",
            [[f"{hunt_id}{STOP_MARK}", 0, 0, datetime.fromtimestamp(now, tz=UTC), reason]],
            column_names=_STATE_COLUMNS,
            database=self._db,
        )

    # ---- runs (row count + operator run-now) --------------------------

    def record_run(
        self,
        hunt_id: str,
        fire: int,
        rows_written: int,
        *,
        status: str = "completed",
        error: str = "",
        duration_ms: float = 0.0,
        cost_window_minutes: int = 0,
        cost_estimate: str = "",
        run_now: bool = False,
        alert: RunAlert | None = None,
    ) -> None:
        """Record a finished fire (replaces any request for that same fire).

        ``completed`` is a fire whose statements committed, with *error* naming any rule
        the hunt ran without. ``failed`` is one that raised. A failed *run_now* fire keeps its ``requested`` status with the error
        beside it, so the request stays pending until a fire succeeds. An *alert* goes
        on the row in the same write. Without one, an alert the row still waits on stays.
        """
        if status not in ("completed", "failed"):
            raise ValueError(f"a finished fire is completed or failed, not {status!r}")
        error = error.strip()
        if len(error) > _ERROR_LIMIT:
            error = error[:_ERROR_LIMIT]
        stored = status
        if status == "failed" and run_now:
            stored = "requested"
            # The executions list tells a failed attempt from a queued one by its error.
            error = error or "failed"
        if alert is None:
            owed = _KEPT_ALERT
            bound: dict[str, str | int] = {"waiting": AlertStatus.WAITING.value}
        else:
            owed = (
                "{alert_status:String}, {alert_tries:UInt32}, "
                "{alert_error:String}, {alert_owed:String}"
            )
            bound = alert.columns()
        self._with_quorum(
            lambda: self._ch.command(
                f"INSERT INTO {self._qdb}.hunt_run "  # noqa: S608 - quoted configured database, values bound
                f"({', '.join(_RUN_COLUMNS + _ALERT_COLUMNS)}, updated) "
                "SELECT {hunt_id:String}, {fire:Int64}, {status:String}, {rows_written:UInt64}, "
                "{error:String}, {duration_ms:Float64}, {cost_window_minutes:UInt32}, "
                f"{{cost_estimate:String}}, {owed}, "
                # An aggregate with no GROUP BY gives one row even where the fire has none yet.
                "greatest(now64(3), max(updated) + toIntervalMillisecond(1)) "
                f"FROM {self._qdb}.hunt_run FINAL "
                "WHERE hunt_id = {hunt_id:String} AND fire = {fire:Int64}",
                parameters={
                    "hunt_id": hunt_id,
                    "fire": fire,
                    "status": stored,
                    "rows_written": int(rows_written),
                    "error": error,
                    "duration_ms": float(duration_ms),
                    "cost_window_minutes": int(cost_window_minutes),
                    "cost_estimate": cost_estimate,
                    **bound,
                },
                settings={**self._lease_writes(), **READ_SETTINGS},
            )
        )

    # ---- alerts still owed --------------------------------------------

    def record_alert(self, hunt_id: str, fire: int, alert: RunAlert) -> bool:
        """Rewrite the fire's run row with *alert*, keeping every other column.

        Returns:
            False when the row no longer waits on this alert as its sender last saw it.
        """
        columns = alert.columns()
        result = self._with_quorum(
            lambda: self._ch.command(
                f"INSERT INTO {self._qdb}.hunt_run SELECT * REPLACE("  # noqa: S608 - quoted configured database, values bound
                "{status:String} AS alert_status, {tries:UInt32} AS alert_tries, "
                "{error:String} AS alert_error, {owed:String} AS alert_owed, "
                # A later version than the row it replaces, whatever the replica's clock says.
                "greatest(now64(3), r.updated + toIntervalMillisecond(1)) AS updated) "
                f"FROM {self._qdb}.hunt_run AS r FINAL "
                "WHERE r.hunt_id = {h:String} AND r.fire = {f:Int64} "
                "AND r.alert_status = {waiting:String} AND r.alert_tries = {was:UInt32} "
                # A fire run again can put another alert on the row at the same try.
                "AND JSONExtractInt(r.alert_owed, 'since') = {since:Int64} "
                "AND JSONExtractInt(r.alert_owed, 'joins') = {joins:Int64}",
                parameters={
                    "h": hunt_id,
                    "f": fire,
                    "waiting": AlertStatus.WAITING.value,
                    "was": alert.row_tries,
                    "since": alert.since,
                    "joins": alert.joins,
                    "status": columns["alert_status"],
                    "tries": columns["alert_tries"],
                    "error": columns["alert_error"],
                    "owed": columns["alert_owed"],
                },
                settings={**self._lease_writes(), **READ_SETTINGS},
            )
        )
        return written_rows(result) > 0

    def owed_alerts(self) -> list[OwedAlert]:
        """Every waiting alert that is due, the oldest first."""
        rows = self._ch.query(
            "SELECT hunt_id, fire, JSONExtract(alert_owed, 'owed', 'Array(String)'), "  # noqa: S608 - quoted configured database, values bound
            "JSONExtractInt(alert_owed, 'since') AS since "
            f"FROM {self._qdb}.hunt_run FINAL "
            # Keeps the FINAL read to the keys that ever waited.
            f"WHERE (hunt_id, fire) IN (SELECT hunt_id, fire FROM {self._qdb}.hunt_run "
            "WHERE alert_status = {waiting:String}) AND alert_status = {waiting:String} "
            f"AND {_DUE} ORDER BY since, hunt_id, fire",
            parameters={"waiting": AlertStatus.WAITING.value},
            settings=READ_SETTINGS,
        ).result_rows
        return [
            OwedAlert(str(hunt), int(fire), tuple(names), int(since))
            for hunt, fire, names, since in rows
        ]

    def waiting_alert(self, hunt_id: str, fire: int) -> tuple[RunAlert | None, int]:
        """The alert the fire's row still waits on, or None, and ClickHouse's time."""
        return self._read_alert(hunt_id, fire)

    def due_alert(self, hunt_id: str, fire: int) -> tuple[RunAlert, int] | None:
        """The alert the fire's row waits on and ClickHouse's time, or None where none is due."""
        alert, now = self._read_alert(hunt_id, fire, f"AND {_DUE}")
        return (alert, now) if alert else None

    def _read_alert(self, hunt_id: str, fire: int, only: str = "") -> tuple[RunAlert | None, int]:
        # With no GROUP BY the time comes back even where no alert waits.
        rows = self._ch.query(
            "SELECT toInt64(now()), groupArray((alert_tries, alert_error, alert_owed)) "  # noqa: S608 - quoted configured database, values bound
            f"FROM {self._qdb}.hunt_run FINAL WHERE hunt_id = {{h:String}} "
            f"AND fire = {{f:Int64}} AND alert_status = {{waiting:String}} {only}",
            parameters={"h": hunt_id, "f": fire, "waiting": AlertStatus.WAITING.value},
            settings=READ_SETTINGS,
        ).result_rows
        now, waiting = rows[0]
        if not waiting:
            return None, int(now)
        tries, error, owed = waiting[0]
        return RunAlert.waiting(int(tries), str(error), str(owed)), int(now)

    def fire_held(self, hunt_id: str, fire: int) -> bool:
        """Whether any runner's marker on the hunt is live for *fire*.

        A rival's dropped claim can be the hunt's latest row while the holder still runs.
        """
        rows = self._ch.query(
            f"SELECT count() FROM {self._qdb}.hunt_lease FINAL "  # noqa: S608 - quoted configured database, values bound
            "WHERE startsWith(hunt_id, {prefix:String}) AND fire = {f:Int64} "
            "AND lease_until > toInt64(now())",
            parameters={"prefix": f"{hunt_id}{_MARKER}", "f": fire},
            settings=READ_SETTINGS,
        ).result_rows
        return int(rows[0][0]) > 0

    def record_misses(
        self,
        hunt_id: str,
        fire: int,
        missed: Mapping[str, str],
        window: tuple[int, int],
        *,
        partly: Collection[str] = (),
    ) -> None:
        """Record each rule that didn't read *window*, by rule id, and why.

        A miss is a failed run of ``<hunt_id>::<rule_id>``, a name no hunt can have. A rule
        in *partly* read it for some orgs, so its run is completed with an error. A miss an
        earlier try of the fire left, and this one didn't have, is completed with none.
        """
        start, end = (datetime.fromtimestamp(at, tz=UTC).isoformat() for at in window)
        prefix = f"{hunt_id}{RULE_MARK}"
        earlier = self._ch.query(
            f"SELECT DISTINCT hunt_id FROM {self._qdb}.hunt_run "  # noqa: S608 - quoted configured database, values bound
            "WHERE fire = {fire:Int64} AND startsWith(hunt_id, {prefix:String})",
            parameters={"fire": fire, "prefix": prefix},
        ).result_rows
        runs = {str(run): ("completed", "") for (run,) in earlier} | {
            f"{prefix}{rule_id}": (
                "completed" if rule_id in partly else "failed",
                f"missed {start} to {end}: {reason}"[:_ERROR_LIMIT],
            )
            for rule_id, reason in missed.items()
        }
        rows = [[run, fire, status, 0, error, 0.0, 0, ""] for run, (status, error) in runs.items()]
        if rows:
            self._insert_kept("hunt_run", rows, _RUN_COLUMNS)

    def request_run(self, hunt_id: str, fire: int) -> None:
        """Mark a hunt due at *fire*, for the running runner to claim on its next poll.

        This is the whole of run-now: no push, no listener. The runner reads these
        with the same never-double-run machinery it uses for a scheduled fire. An alert
        that an earlier fire of the same second still waits on stays on the row.
        """
        self._with_quorum(
            lambda: self._ch.command(
                f"INSERT INTO {self._qdb}.hunt_run "  # noqa: S608 - quoted configured database, values bound
                f"(hunt_id, fire, status, rows_written, {', '.join(_ALERT_COLUMNS)}, updated) "
                f"SELECT {{hunt_id:String}}, {{fire:Int64}}, 'requested', 0, {_KEPT_ALERT}, "
                "greatest(now64(3), max(updated) + toIntervalMillisecond(1)) "
                f"FROM {self._qdb}.hunt_run FINAL "
                "WHERE hunt_id = {hunt_id:String} AND fire = {fire:Int64}",
                parameters={
                    "hunt_id": hunt_id,
                    "fire": fire,
                    "waiting": AlertStatus.WAITING.value,
                },
                settings={**self._lease_writes(), **READ_SETTINGS},
            )
        )

    def pending_runs(self, now: int | None = None) -> dict[str, int]:
        """Every hunt with an outstanding run-now request, as {hunt_id: fire}.

        ONE query per tick rather than one per hunt: the runner asks once and looks
        the answer up per spec. A request whose fire the watermark has passed is
        already served, so it is filtered here rather than re-run.
        """
        now = self.now() if now is None else now
        rows = self._ch.query(pending_runs_sql(self._qdb), parameters={"now": now}).result_rows
        return {str(row[0]): int(row[1]) for row in rows}

    # ---- heartbeat (runner liveness) ----------------------------------

    def heartbeat(self, now: int, poll_seconds: float) -> None:
        """Record that this runner ticked at *now*, on a *poll_seconds* cadence."""
        self._ch.insert(
            "hunt_runner_heartbeat",
            [[self._worker_id, int(now), float(poll_seconds)]],
            column_names=["runner_id", "seen", "poll_seconds"],
            database=self._db,
        )

    def record_overrun(self, hunt_id: str) -> None:
        """Flag a hunt too-aggressive and bump its overrun count (UI signal).

        Read-then-insert (CH has no atomic increment). The count is a soft UI
        signal, so an approximate value under rare contention is acceptable.
        """
        current = self.get_state(hunt_id)
        count = (current.overrun_count if current else 0) + 1
        self._write_state(HuntStateRow(hunt_id=hunt_id, overrun_count=count, too_aggressive=True))
