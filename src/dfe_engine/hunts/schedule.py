#  Project:      dfe-engine
#  File:         hunts/schedule.py
#  Purpose:      Hunt schedule: interval reduction, load-spread and the KEDA due query
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""When a hunt fires, and the pure-SQL view of that for KEDA.

A rate hunt fires on a FIXED interval. The native schedule form is a duration string
("5m", "1h30m"). A cron expression is an alias, reduced to its tightest recurring gap,
so an irregular cron (business hours only) fires more often than its sparse windows
imply. Either way the runner only sees ``interval_seconds``.

Each hunt gets a deterministic offset below its interval, derived from its id, so hunts
on one interval start at different points in it. With the auto leveller chosen
(:mod:`dfe_engine.hunts.schedule_mode`) the phase smoother learns better offsets and
writes them to ``hunt_schedule``, and the runner, the API and KEDA all read that one
table, so every fire-time function here takes an explicit ``offset`` that wins over the
hash.

KEDA can only wake the FIRST worker if "is any hunt due?" is answerable with NO
worker running, i.e. as a ClickHouse query KEDA runs itself. The per-hunt schedule
(interval + phase offset) is MATERIALISED into ``hunt_schedule``: the engine API
publishes it after every hunt change, a running hunt runner publishes it at start and on
every spec reload, and ``dfe-hunt-runner materialise`` writes it once. The scaler query
counts due-and-unclaimed hunts with the SAME arithmetic the worker uses
(``latest_fire``): for interval I and offset P, boundary = now // I * I, fire =
boundary + P once now >= boundary + P, else boundary + P - I, and the hunt is due iff

    (watermark < fire      # that fire is not already completed
     OR a pending run-now) # an operator asked and the watermark has not passed it
    AND no active lease    # it is not currently running
    AND not auto-disabled  # the runner has not stopped it

That parity with the worker's own skip conditions (``runner.tick``) is what makes
scale-to-zero safe: KEDA wakes a worker precisely when one would find work, and scales
to zero precisely when one would idle. See docs/data-plane/hunt-runner-scaling.md.
"""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from croniter import CroniterBadCronError, croniter
from scalo.logger import logger

from dfe_engine.clickhouse.inserts import keep_identical_rows
from dfe_engine.clickhouse.quoting import quote_identifier
from dfe_engine.hunts.hunt_spec import HuntSpec, unread_of
from dfe_engine.schema.require import require_objects
from dfe_engine.settings import PHASE_SPREAD_FRACTION

# Unit suffix -> seconds. Ordered largest-first only for readability. The parser
# accepts the units in any order and sums compound forms ("2d12h", "1h30m").
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

# A well-formed duration is one-or-more <int><unit> segments with nothing else.
# Anchored so a stray character ("5m!", "1h banana") fails rather than parsing the
# valid prefix. Each segment is captured for summing.
_DURATION_SEGMENT = re.compile(r"(\d+)([smhd])")
_DURATION_FULL = re.compile(r"(?:\d+[smhd])+$")

# Cron metacharacters that mark a bare (single-field-looking) string as a cron
# rather than a duration: the wildcard, step, list, and range operators. A leading
# '-' is a numeric sign, not a range, so it is handled separately by the caller.
_CRON_METACHARS = frozenset("*/,")

# Ten years: past any real schedule (a 29 February cron fires every 4 to 8 years),
# and far below the ~1.8e308 where the float phase arithmetic overflows.
MAX_INTERVAL_SECONDS = 10 * 366 * 86400


def duration_to_seconds(value: str) -> int:
    """Parse a duration string ("30s", "5m", "1h30m", "2d12h") to whole seconds.

    Compound forms sum their segments. Raises ValueError on anything that is not a
    well-formed <int><unit> sequence (empty, unknown unit, stray characters) so a
    typo surfaces as a config error instead of a silently-wrong interval.
    """
    text = "".join(value.split()).lower()
    if not _DURATION_FULL.fullmatch(text):
        raise ValueError(
            f"Invalid duration: {value!r}. Expected <number><s|m|h|d> segments, e.g. '1h30m'"
        )
    total = 0
    for amount, unit in _DURATION_SEGMENT.findall(text):
        total += int(amount) * _UNIT_SECONDS[unit]
    return total


def _fire_deltas(expr: str, samples: int) -> list[float]:
    """Gaps between samples+1 consecutive cron fire times, from a fixed epoch.

    start_time=0 keeps the sampling deterministic (not dependent on wall-clock), so
    the derived interval is stable across processes. Raises ValueError on a bad cron
    (croniter raises CroniterBadCronError or ValueError depending on the fault).
    """
    try:
        itr = croniter(expr, start_time=0)
        fires = [itr.get_next(float) for _ in range(samples + 1)]
    except (CroniterBadCronError, ValueError) as exc:
        raise ValueError(f"not a valid cron expression: {expr!r}") from exc
    return [fires[i + 1] - fires[i] for i in range(len(fires) - 1)]


def cron_to_interval_seconds(expr: str, *, samples: int = 6) -> int:
    """Smallest recurring gap (seconds) between consecutive cron fire times.

    The runner needs ONE interval, so we take the tightest observed gap - that is
    the interval a rate hunt must keep up with. A wider gap elsewhere just means the
    hunt occasionally has slack. Clamped to >= 1 so the spread/due maths never sees
    a zero interval. Raises ValueError on a bad cron.
    """
    deltas = _fire_deltas(expr, samples)
    return max(1, int(min(deltas)))


def is_irregular(expr: str, *, samples: int = 6) -> bool:
    """True if the cron's fire-gaps vary (so its min-interval is an approximation).

    Lets a caller warn that an irregular cron (business-hours-only, day-of-week
    restricted, ...) is being flattened to its tightest gap and will fire more often
    than the sparse windows imply. Raises ValueError on a bad cron.
    """
    deltas = _fire_deltas(expr, samples)
    return len(set(deltas)) > 1


def parse_interval(value: str | int) -> int:
    """Reduce a schedule value (int seconds, duration, or cron) to interval seconds.

    Dispatch rules:
      - an int, or an all-digits string, IS seconds (already the interval);
      - a string with whitespace (a multi-field cron) OR a cron metacharacter
        (* / , or a non-leading '-') is a cron -> cron_to_interval_seconds;
      - otherwise a duration string -> duration_to_seconds.
    Raises ValueError if nothing parses, or the interval passes
    MAX_INTERVAL_SECONDS, so a bad schedule fails loudly at load.
    """
    interval = _parse_interval_unbounded(value)
    if interval > MAX_INTERVAL_SECONDS:
        raise ValueError(
            f"schedule interval {interval}s is over the {MAX_INTERVAL_SECONDS}s ceiling"
        )
    return interval


def _parse_interval_unbounded(value: str | int) -> int:
    """Read a schedule value as interval seconds, with no ceiling (parse_interval's body)."""
    if isinstance(value, int):
        return value

    text = value.strip()
    if not text:
        raise ValueError("empty schedule value")

    if text.isdigit():
        return int(text)

    # A '-' that is not the leading sign is a cron range (e.g. "1-5"). A leading
    # '-' would be a (nonsensical here) negative number, left for duration parsing
    # to reject.
    has_inner_dash = "-" in text[1:]
    looks_like_cron = (
        any(ch.isspace() for ch in text)
        or any(ch in _CRON_METACHARS for ch in text)
        or has_inner_dash
    )

    if looks_like_cron:
        if is_irregular(text):
            logger.warning(f"irregular cron {text!r} approximated to its min interval")
        return cron_to_interval_seconds(text)

    return duration_to_seconds(text)


def phase_offset(
    hunt_id: str, interval_seconds: int, fraction: float = PHASE_SPREAD_FRACTION
) -> int:
    """Stable per-hunt offset in [0, interval*fraction). Deterministic from id.

    ``fraction`` is ``hunts.phase_spread_fraction``: every caller that decides a fire
    time passes it, or the runner, the KEDA schedule and the API disagree on when a hunt fires.
    """
    window = max(1, int(interval_seconds * fraction))
    digest = int(hashlib.sha256(hunt_id.encode()).hexdigest(), 16)
    return digest % window


def effective_offset(
    hunt_id: str, interval_seconds: int, fraction: float, offset: int | None
) -> int:
    """The learned *offset* when one is given, else the hash offset."""
    return offset if offset is not None else phase_offset(hunt_id, interval_seconds, fraction)


def next_due(
    hunt_id: str,
    interval_seconds: int,
    now_epoch: int,
    fraction: float = PHASE_SPREAD_FRACTION,
    offset: int | None = None,
) -> int:
    """Next fire time = next interval boundary + the hunt's phase offset."""
    phase = effective_offset(hunt_id, interval_seconds, fraction, offset)
    boundary = (now_epoch // interval_seconds) * interval_seconds
    due = boundary + phase
    if due <= now_epoch:
        due += interval_seconds
    return due


def current_fire(
    hunt_id: str,
    interval_seconds: int,
    now_epoch: int,
    fraction: float = PHASE_SPREAD_FRACTION,
    offset: int | None = None,
) -> int:
    """The scheduled fire time for the CURRENT interval (boundary + offset)."""
    phase = effective_offset(hunt_id, interval_seconds, fraction, offset)
    return (now_epoch // interval_seconds) * interval_seconds + phase


def latest_fire(
    hunt_id: str,
    interval_seconds: int,
    now_epoch: int,
    fraction: float = PHASE_SPREAD_FRACTION,
    offset: int | None = None,
) -> int:
    """The most recent scheduled fire at or before now.

    This interval's fire once it has arrived, else the previous interval's. A fire
    stays owed until its watermark is written, so a runner whose ticks all land
    before the offset (a 46s offset polled at :00/:15/:30/:45) still runs the hunt
    once per interval instead of never.
    """
    fire = current_fire(hunt_id, interval_seconds, now_epoch, fraction, offset)
    return fire if now_epoch >= fire else fire - interval_seconds


_COLUMNS = ["hunt_id", "interval_seconds", "phase_offset", "enabled"]

# The schedule table, by manifest id. The engine's schema phase creates it.
_SCHEDULE_ID = "data.hunt_schedule"


def ensure_schedule_schema(ch: Any, database: str) -> None:
    """Assert the materialised schedule table exists. The engine's schema phase makes it.

    A read, not an apply. A literal CREATE here would pin
    ``ReplacingMergeTree`` with no ``ON CLUSTER``, which is correct on a single
    node and lands on one replica of a cluster -- the exact failure
    ``tables/internal/hunt_schedule.yaml`` warns against in its own header.
    """
    require_objects(ch, database=database, object_ids=(_SCHEDULE_ID,), what="the hunt schedule")


@dataclass(frozen=True, slots=True)
class ScheduleRow:
    """One enabled hunt's row in ``hunt_schedule``.

    Attributes:
        interval_seconds: The interval the offset was written for.
        phase_offset: Seconds into the interval the hunt fires.
        updated: Epoch seconds the row was last written, the smoother's cool-down clock.
    """

    interval_seconds: int
    phase_offset: int
    updated: int


def read_schedule_rows(ch: Any, database: str) -> dict[str, ScheduleRow]:
    """Every enabled hunt's row as the table stands, newest write per hunt."""
    rows = ch.query(
        "SELECT hunt_id, interval_seconds, phase_offset, toUnixTimestamp(last_updated) FROM ("  # noqa: S608 - quoted configured database
        "SELECT hunt_id, argMax(interval_seconds, updated) AS interval_seconds, "
        "argMax(phase_offset, updated) AS phase_offset, argMax(enabled, updated) AS enabled, "
        "max(updated) AS last_updated "
        f"FROM {quote_identifier(database)}.hunt_schedule GROUP BY hunt_id) WHERE enabled = 1"
    ).result_rows
    return {str(r[0]): ScheduleRow(int(r[1]), int(r[2]), int(r[3])) for r in rows}


def read_schedule(ch: Any, database: str) -> dict[str, tuple[int, int]]:
    """Every enabled hunt's ``(interval_seconds, phase_offset)`` as the table stands."""
    rows = read_schedule_rows(ch, database)
    return {hunt_id: (row.interval_seconds, row.phase_offset) for hunt_id, row in rows.items()}


def write_offsets(ch: Any, database: str, offsets: Mapping[str, tuple[int, int]]) -> None:
    """Write ``hunt_id -> (interval_seconds, phase_offset)`` rows, enabled, touching no other hunt.

    The smoother writes one moved hunt this way, so ``updated`` moves only for that
    hunt and the cool-down it clocks stays per hunt.
    """
    rows = [[hunt_id, interval, offset, 1] for hunt_id, (interval, offset) in offsets.items()]
    if rows:
        ch.insert(
            "hunt_schedule",
            rows,
            column_names=_COLUMNS,
            database=database,
            settings=keep_identical_rows(ch),
        )


def learned_offsets(
    schedule: Mapping[str, tuple[int, int]], specs: Mapping[str, HuntSpec]
) -> dict[str, int]:
    """The offsets in *schedule* still valid for *specs*: the hunt exists and its interval is unchanged.

    An interval change drops the hunt back to its hash offset until the smoother
    writes a new one, because an offset learned for one interval says nothing about
    another.
    """
    offsets = {}
    for hunt_id, (interval, offset) in schedule.items():
        spec = specs.get(hunt_id)
        if spec is not None and spec.interval_seconds == interval:
            offsets[hunt_id] = offset
    return offsets


def publish_schedule(
    ch: Any,
    database: str,
    specs: Mapping[str, HuntSpec],
    *,
    fraction: float = PHASE_SPREAD_FRACTION,
    offsets: Mapping[str, int] | None = None,
    keep_learned: bool = False,
) -> int:
    """Materialise the schedule KEDA scales on. Returns live count.

    Brings the table to one enabled=1 row per live hunt carrying its offset from
    *offsets* where that names it, else the SAME hash offset the worker computes, and
    tombstones (enabled=0) any hunt that was enabled before but is absent now, so a
    deleted hunt no longer wakes KEDA. With *keep_learned*, an offset the table already
    holds for a hunt whose interval is unchanged is kept (:func:`learned_offsets`), read
    in the same snapshot the rows are compared against, so a smoother move between two
    reads cannot be put back. The smoother passes the offsets it learned as *offsets*.

    Idempotent, and writes only the rows that differ from the table. ``updated`` is
    the smoother's per-hunt cool-down clock, so a hunt whose row is already right
    keeps its clock, and a publish racing the smoother's move cannot put back an
    offset the smoother just wrote. A hunt removed and then re-added writes a block
    identical to an earlier one, and it has to land over the tombstone, so the insert
    keeps identical rows.
    """
    ensure_schedule_schema(ch, database)
    current = read_schedule(ch, database)
    learned = dict(offsets or {})
    if keep_learned:
        learned = learned_offsets(current, specs) | learned
    rows: list[list[Any]] = []
    live_ids: set[str] = set()
    for spec in specs.values():
        live_ids.add(spec.hunt_id)
        offset = effective_offset(
            spec.hunt_id, spec.interval_seconds, fraction, learned.get(spec.hunt_id)
        )
        if current.get(spec.hunt_id) != (spec.interval_seconds, offset):
            rows.append([spec.hunt_id, spec.interval_seconds, offset, 1])
    gone = set(current) - live_ids - unread_of(specs)
    for hunt_id in gone:
        rows.append([hunt_id, 0, 0, 0])  # tombstone: enabled=0, filtered before any intDiv
    if rows:
        ch.insert(
            "hunt_schedule",
            rows,
            column_names=_COLUMNS,
            database=database,
            settings=keep_identical_rows(ch),
        )
        logger.info(
            "hunt_schedule written",
            hunts=len(rows) - len(gone),
            tombstoned=len(gone),
        )
    return len(live_ids)


# The runner's stop on a hunt is its own hunt_state row, keyed ``<hunt_id>#stopped``, so
# the counter row's read-then-write never carries it and no overrun can overwrite it.
STOP_MARK = "#stopped"


def pending_runs_sql(qdb: str, *, now: str = "{now:Int64}") -> str:
    """Each run-now still to serve, as ``hunt_id, fire``, as of *now*.

    A request whose fire the watermark has passed is served, by that fire or a later
    one, so it is not pending. The runner, the run status and KEDA read the same rows.

    Args:
        qdb: The quoted data database.
        now: The SQL for the time in epoch seconds, a bound parameter by default.
    """
    return (
        "SELECT r.hunt_id AS hunt_id, r.fire AS fire FROM ("  # noqa: S608 - quoted configured database, values bound
        "SELECT hunt_id, fire FROM ("
        "SELECT hunt_id, fire, argMax(status, updated) AS status "
        f"FROM {qdb}.hunt_run GROUP BY hunt_id, fire) WHERE status = 'requested'"
        ") r LEFT JOIN (SELECT hunt_id, argMax(watermark, updated) AS wm "
        f"FROM {qdb}.hunt_watermark GROUP BY hunt_id) w USING (hunt_id) "
        f"WHERE r.fire <= {now} AND coalesce(w.wm, 0) < r.fire"
    )


def due_query(database: str) -> str:
    """The KEDA ClickHouse-scaler query: hunts due and unclaimed, or owing an alert that is due.

    A run-now still to serve makes its hunt due, and a hunt the runner has stopped is
    never due, as the runner's tick reads them.

    An owed alert counts, or a runner scaled to zero would never send it. The hunt
    half is pure-SQL parity with latest_fire + runner.tick's skip conditions. The
    enabled=1 filter is applied in the inner subquery so a tombstone (interval=0)
    can never reach the intDiv (no divide-by-zero). KEDA scales workers on this
    count (targetValue = hunts-per-worker) and to zero when it returns 0.
    """
    current = "(intDiv(toInt64(now()), s.interval_seconds) * s.interval_seconds + s.phase_offset)"
    fire = f"if(toInt64(now()) >= {current}, {current}, {current} - s.interval_seconds)"
    db = quote_identifier(database)
    requested = pending_runs_sql(db, now="toInt64(now())")
    stopped = (
        f"SELECT substring(hunt_id, 1, length(hunt_id) - {len(STOP_MARK)}) "  # noqa: S608 - quoted configured database
        f"FROM {db}.hunt_state WHERE endsWith(hunt_id, '{STOP_MARK}') GROUP BY hunt_id "
        "HAVING tupleElement(argMax(tuple(auto_disabled_at), updated), 1) IS NOT NULL"
    )
    return (
        "SELECT count() AS due FROM ("  # noqa: S608 - quoted configured database
        "SELECT s.hunt_id AS hunt_id FROM ("
        "SELECT hunt_id, interval_seconds, phase_offset FROM ("
        "SELECT hunt_id, argMax(interval_seconds, updated) AS interval_seconds, "
        "argMax(phase_offset, updated) AS phase_offset, argMax(enabled, updated) AS enabled "
        f"FROM {db}.hunt_schedule GROUP BY hunt_id) WHERE enabled = 1) s "
        "LEFT JOIN (SELECT hunt_id, argMax(watermark, updated) AS wm "
        f"FROM {db}.hunt_watermark GROUP BY hunt_id) w USING (hunt_id) "
        "LEFT JOIN (SELECT hunt_id, argMax(lease_until, claimed) AS lu "
        f"FROM {db}.hunt_lease GROUP BY hunt_id) l USING (hunt_id) "
        f"WHERE (coalesce(w.wm, 0) < {fire} "
        f"OR s.hunt_id IN (SELECT hunt_id FROM ({requested}))) "
        "AND coalesce(l.lu, 0) <= toInt64(now()) "
        f"AND s.hunt_id NOT IN ({stopped}) "
        "UNION DISTINCT "
        # Keeps the FINAL read to the keys that ever waited.
        f"SELECT hunt_id FROM {db}.hunt_run FINAL WHERE (hunt_id, fire) IN "
        f"(SELECT hunt_id, fire FROM {db}.hunt_run WHERE alert_status = 'waiting') "
        "AND alert_status = 'waiting' "
        "AND JSONExtractInt(alert_owed, 'next_try') <= toInt64(now()))"
    )


def due_count(ch: Any, database: str) -> int:
    """Run due_query and return the backlog count (KEDA's metric, also for the UI)."""
    rows = ch.query(due_query(database)).result_rows
    return int(rows[0][0]) if rows else 0
