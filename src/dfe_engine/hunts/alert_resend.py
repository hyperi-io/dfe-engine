#  Project:      dfe-engine
#  File:         hunts/alert_resend.py
#  Purpose:      Send a fire's alert, and send it again to the destinations that missed it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Keep each fire's alert on its run row until every destination has it.

The row is written before anything is sent, so a runner that stops part way leaves it
to the next one. A destination that took it and didn't answer may get it twice.

A retry claims ``<hunt_id>#alert`` with the runner's lease, so two runners never send
the same one and a retry never holds up the hunt's own fire.
"""

import time
from collections.abc import Callable, Mapping, Sequence
from itertools import groupby
from typing import Any

from scalo.logger import logger

from dfe_engine.hunts.ch_coordinator import ALERT_MARK, ChCoordinator, OwedAlert
from dfe_engine.hunts.delivery import MatchNotifier
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.run_alert import Miss, RunAlert
from dfe_engine.hunts.runner_metrics import HuntRunnerMetrics

# Retries run between ticks, so one tick spends no longer than this on them.
_TICK_SECONDS = 30.0

type AlertsOf = Callable[[str], Mapping[str, Any] | None]
"""A hunt's ``alerts`` block as it is now, or None when the hunt was deleted."""


class RunAlerts:
    """Sends the alerts of a runner's fires, and tries again those a destination missed.

    Args:
        coordinator: The run rows and the lease a retry is claimed with.
        notifier: Writes the message and sends it to one destination.
        metrics: Counts each try by what the run then shows.
        limit_seconds: How long an alert is tried again for (``hunts.alert_retry_seconds``).
        alerts_of: A hunt's ``alerts`` block as it is now, or None when it was deleted.
        monotonic: Injectable clock the tick's share of time is measured on.
    """

    def __init__(
        self,
        coordinator: ChCoordinator,
        notifier: MatchNotifier,
        metrics: HuntRunnerMetrics,
        *,
        limit_seconds: int,
        alerts_of: AlertsOf,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._coord = coordinator
        self._notifier = notifier
        self._metrics = metrics
        self._limit = limit_seconds
        self._alerts_of = alerts_of
        self._monotonic = monotonic

    def start(
        self, spec: HuntSpec, rows_written: int, matched: Mapping[str, int] | None
    ) -> RunAlert | None:
        """The fire's alert with its first try begun, for the run row to hold before it is sent."""
        now = self._coord.now()
        alert = self._notifier.compose(spec, rows_written, matched, now)
        return alert.started(now, self._limit) if alert else None

    def send(self, spec: HuntSpec, fire: int, alert: RunAlert) -> None:
        """Send a fire's alert under the hunt's own lease. It never raises."""
        try:
            self._deliver(spec.hunt_id, fire, alert, spec.alerts, spec.hunt_id, {})
        except Exception as exc:  # the row says it is waiting, so a later tick takes it up
            logger.warning(
                "hunt alert left for a later tick",
                hunt_id=spec.hunt_id,
                fire=fire,
                error=str(exc),
            )

    def auto_disabled(self, spec: HuntSpec, fire: int, reason: str) -> None:
        """Owe the hunt's destinations word that the runner stopped it, on the failed fire's row."""
        now = self._coord.now()
        alert = self._notifier.compose_auto_disabled(spec, reason, now)
        if alert is None or self._coord.record_alert(spec.hunt_id, fire, alert):
            return
        # No row holds it, so it is tried this once.
        misses = {}
        for name in alert.owed:
            miss = self._notifier.send(name, spec.alerts, alert.title, alert.body)
            if miss:
                misses[name] = miss
        if misses:
            logger.error(
                "auto-disable alert not delivered, and no run row to hold it",
                hunt_id=spec.hunt_id,
                missed=sorted(misses),
            )

    def retry(self) -> None:
        """Try again every waiting alert that is due, the oldest first. It never raises."""
        try:
            due = self._coord.owed_alerts()
        except Exception as exc:
            logger.warning("waiting hunt alerts unreadable this tick", error=str(exc))
            return
        began = self._monotonic()
        # A destination that misses one is not tried again this tick.
        down: dict[str, Miss] = {}
        by_hunt = sorted(due, key=lambda owed: owed.hunt_id)
        hunts = [list(group) for _, group in groupby(by_hunt, key=lambda owed: owed.hunt_id)]
        for owed in sorted(hunts, key=lambda group: min(o.since for o in group)):
            if self._monotonic() - began > _TICK_SECONDS:
                return
            try:
                self._retry_hunt(owed, down, began)
            except Exception as exc:  # one hunt's alerts don't hold back another's
                logger.warning("hunt alert retry failed", hunt_id=owed[0].hunt_id, error=str(exc))

    def _expired(self, since: int) -> bool:
        return self._coord.now() >= since + self._limit

    def _retry_hunt(self, owed: Sequence[OwedAlert], down: dict[str, Miss], began: float) -> None:
        worth = [o for o in owed if self._expired(o.since) or not set(o.names) <= down.keys()]
        if not worth:
            return
        hunt_id = worth[0].hunt_id
        key = f"{hunt_id}{ALERT_MARK}"
        if not self._coord.try_claim(key, worth[0].fire):
            return
        with self._coord.held(key, worth[0].fire):
            alerts: Mapping[str, Any] | None = None
            try:
                alerts = self._alerts_of(hunt_id)
                deleted = alerts is None
            except Exception as exc:  # unread is not deleted: each destination stays owed
                logger.warning("hunt alerts unreadable", hunt_id=hunt_id, error=str(exc))
                deleted = False
            for one in worth:
                if self._monotonic() - began > _TICK_SECONDS:
                    return
                # The fire that wrote it may still be sending it.
                if self._coord.fire_held(hunt_id, one.fire):
                    continue
                kept = self._coord.owed_alert(hunt_id, one.fire)
                if kept is None or kept.next_try > self._coord.now():
                    continue
                if deleted:
                    self._save(hunt_id, one.fire, kept.dropped("the hunt was deleted"))
                    continue
                trying = kept.started(self._coord.now(), self._limit)
                # Stored first, so a runner that stops mid-send leaves it waiting its turn.
                self._save(hunt_id, one.fire, trying, count=False)
                self._deliver(hunt_id, one.fire, trying, alerts, key, down)

    def _deliver(
        self,
        hunt_id: str,
        fire: int,
        alert: RunAlert,
        alerts: Mapping[str, Any] | None,
        lease: str,
        down: dict[str, Miss],
    ) -> None:
        """Send *alert* to each destination owed it, under the lease *lease* holds."""
        misses: dict[str, Miss] = {}
        left = alert
        for position, name in enumerate(alert.owed, 1):
            self._coord.check_lease(lease)
            miss = down.get(name) or self._notifier.send(name, alerts, alert.title, alert.body)
            if miss:
                misses[name] = miss
                if not miss.gone:
                    down[name] = miss
                continue
            left = left.taken_by(name)
            # Kept as each takes it, so it isn't sent again to one that answered.
            if position < len(alert.owed):
                self._save(hunt_id, fire, left, count=False)
        self._save(hunt_id, fire, alert.ended(misses, self._coord.now(), self._limit))

    def _save(self, hunt_id: str, fire: int, alert: RunAlert, *, count: bool = True) -> None:
        self._coord.record_alert(hunt_id, fire, alert)
        if count:
            self._metrics.alert_tried(hunt_id, outcome=alert.status.value)
