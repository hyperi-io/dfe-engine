#  Project:      dfe-engine
#  File:         hunts/schedule_publish.py
#  Purpose:      Publish hunt_schedule from hunt specs, for the runner and the engine API
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Bring ``hunt_schedule`` to the stored hunts, from the runner and from the engine API.

KEDA scales the hunt runner on ``hunt_schedule``. A runner publishes it at start and
after every spec reload, but at ``minReplicaCount: 0`` no runner is running when a hunt
changes, so the engine API publishes it after every hunt change too. Both go through
:func:`publish_hunt_schedule`, so the rows are the same whichever wrote them.
"""

import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from scalo.logger import logger

from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.hunt_target_check import DETECTION_TABLE
from dfe_engine.hunts.rule_compiler import detection_cap
from dfe_engine.hunts.rule_model import ColumnLookup
from dfe_engine.hunts.schedule import publish_schedule
from dfe_engine.hunts.schedule_mode import ScheduleMode
from dfe_engine.hunts.spec_loader import load_specs
from dfe_engine.schema.applier import SchemaApplyError, live_columns
from dfe_engine.settings import DFESettings


def spec_sources(
    settings: DFESettings,
    database: str,
    rules_dir: str | Path | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """The loader's rule inputs: rule YAML, the default tables, the cap and the lookups.

    A hunt names `rules`, so the loader has to read them to build its SQL. The
    default target is the core detection table in the resolved data database - never
    a hardcoded 'dfe' - used only when neither the rule entry nor the hunt names one.
    A source named without a database is read from that same data database. Every
    compiled rule is capped at ``hunts.max_detections_per_run``, cut to its ceiling,
    and may look values up only in ``hunts.lookup_databases``.

    Args:
        settings: The engine settings.
        database: The data database.
        rules_dir: The rule directory when it is not ``hunts.rules_dir``, as under gitops.
        client: A ClickHouse client, which lets a CEL-only rule read a name its source
            has no column for from ``_json``. Without one every name reads as a column.
    """
    hunts = settings.hunts
    return {
        "rules_dir": hunts.rules_dir if rules_dir is None else rules_dir,
        "default_target": f"{database}.{DETECTION_TABLE}",
        "default_database": database,
        "max_detections": detection_cap(
            hunts.max_detections_per_run, hunts.max_detections_per_run_ceiling
        ),
        "lookup_databases": tuple(hunts.lookup_databases),
        "columns_of": None if client is None else _column_reader(client),
    }


def _column_reader(client: Any) -> ColumnLookup:
    """Reads a table's columns, None when the table is absent or ClickHouse can't be read."""

    def columns_of(database: str, table: str) -> frozenset[str] | None:
        try:
            columns = live_columns(client=client, database=database, table=table)
        except SchemaApplyError as exc:
            logger.warning(
                f"columns of {database}.{table} unavailable, CEL names read as columns: {exc}"
            )
            return None
        return frozenset(columns) or None

    return columns_of


def publish_hunt_schedule(
    ch: Any,
    db: str,
    specs: Mapping[str, HuntSpec],
    settings: DFESettings,
    *,
    mode: ScheduleMode,
) -> int:
    """Bring ``hunt_schedule`` to *specs* as *mode* has it.

    With the auto leveller, an offset learned for a hunt whose interval is unchanged is
    kept. On the simple schedule every hunt goes back to its hash offset. Returns the live
    hunt count.
    """
    return publish_schedule(
        ch,
        db,
        specs,
        fraction=settings.hunts.phase_spread_fraction,
        keep_learned=mode is ScheduleMode.AUTO_LEVEL,
    )


class StoredHuntSchedule:
    """Publishes ``hunt_schedule`` from the stored hunts each time the engine changes one.

    A publish runs on its own thread, so a hunt change is answered without waiting for
    ClickHouse. One that fails is logged once and retried every ``hunts.runner_poll_seconds``,
    as a runner retries on each tick, until one lands. The hunt change that triggered it
    stands either way, and with the runner scaled to zero nothing else would write the
    schedule. Publishes take turns, and each loads the hunts under the turn, so the last
    one to run reads the latest hunts and an earlier one cannot put a stale schedule back.

    Args:
        settings: The engine settings.
        client: Returns the ClickHouse client a publish runs on, called once per publish.
        rules_dir: The directory the hunts' rule files are read from.
        reading: Holds the deploy repo's tree still while the hunt files load.
        mode: The schedule mode now, read by each publish.
    """

    def __init__(
        self,
        settings: DFESettings,
        *,
        client: Callable[[], Any],
        rules_dir: str | Path,
        reading: Callable[[], AbstractContextManager[object]] = nullcontext,
        mode: Callable[[], ScheduleMode] = lambda: ScheduleMode.SIMPLE,
    ) -> None:
        self._mode = mode
        self._settings = settings
        self._client = client
        self._rules_dir = rules_dir
        self._reading = reading
        self._turn = threading.Lock()
        self._timer_guard = threading.Lock()
        self._next: threading.Timer | None = None
        self._next_is_change = False
        self._closed = False
        self._failing = False

    def publish(self, hunt_dir: Path) -> None:
        """Bring ``hunt_schedule`` to the hunts stored in *hunt_dir*, retrying until it lands.

        Returns at once. A publish that has not started yet covers this change too.
        """
        self._start(hunt_dir, delay=0)

    def close(self) -> None:
        """Take no more, publish a change still waiting its turn, and wait for the attempt in flight.

        The wait is two ClickHouse budgets (``clickhouse.interactive_budget_seconds``),
        one for an attempt in flight and one for the change waiting behind it.
        """
        with self._timer_guard:
            self._closed = True
            if self._next is not None and not self._next_is_change:
                self._next.cancel()
            waiting = self._next if self._next_is_change else None
        wait = 2 * self._settings.clickhouse.interactive_budget_seconds
        if waiting is not None:
            waiting.join(timeout=wait)
        elif self._turn.acquire(timeout=wait):
            self._turn.release()

    def _try(self, hunt_dir: Path) -> bool:
        """One publish attempt, called with the turn held. True when it landed."""
        db = self._settings.clickhouse.effective_data_database
        try:
            if not hunt_dir.is_dir():  # load_specs reads a missing directory as no hunts
                raise FileNotFoundError(f"hunt directory {hunt_dir} is missing")
            client = self._client()
            # Loading asks ClickHouse again for each CEL rule, so a down server ends the try here.
            client.query("SELECT 1")
            specs = self._load(hunt_dir, spec_sources(self._settings, db, self._rules_dir, client))
            publish_hunt_schedule(client, db, specs, self._settings, mode=self._mode())
        except Exception as exc:  # the hunt change has already been saved, so this cannot fail it
            if not self._failing:
                logger.warning(
                    "hunt_schedule not published, retrying every runner poll",
                    error=str(exc),
                )
            self._failing = True
            return False
        if self._failing:
            logger.info("hunt_schedule published again")
        self._failing = False
        return True

    def _load(self, hunt_dir: Path, sources: dict[str, Any]) -> dict[str, HuntSpec]:
        """The stored hunts, read with the tree held and ClickHouse asked without it.

        A load that meets a table whose columns are unread runs again once they are read, so
        a slow ClickHouse never holds up a write to the deploy repo.
        """
        read_columns = sources["columns_of"]
        columns: dict[tuple[str, str], frozenset[str] | None] = {}
        unread: set[tuple[str, str]] = set()

        def known(database: str, table: str) -> frozenset[str] | None:
            if (database, table) not in columns:
                unread.add((database, table))
            return columns.get((database, table))

        inputs: dict[str, Any] = {**sources, "columns_of": known}
        while True:
            with self._reading():
                specs = load_specs(hunt_dir, **inputs)
            if not unread:
                return specs
            columns.update({table: read_columns(*table) for table in unread})
            unread.clear()

    def _start(self, hunt_dir: Path, *, delay: float) -> None:
        """Run a publish after *delay* seconds, 0 for a hunt change and more for a retry."""
        is_change = delay == 0
        with self._timer_guard:
            if self._closed or (self._next is not None and (self._next_is_change or not is_change)):
                return
            if self._next is not None:
                self._next.cancel()
            self._next = threading.Timer(delay, self._run, args=(hunt_dir,))
            self._next.daemon = True
            self._next_is_change = is_change
            self._next.start()

    def _run(self, hunt_dir: Path) -> None:
        with self._turn:
            # Cleared under the turn, so changes made while it waited share this publish.
            with self._timer_guard:
                if self._closed and not self._next_is_change:
                    return
                self._next, self._next_is_change = None, False
            if not self._try(hunt_dir):
                self._start(hunt_dir, delay=self._settings.hunts.runner_poll_seconds)
