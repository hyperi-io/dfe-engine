#  Project:      dfe-engine
#  File:         hunts/run_alert.py
#  Purpose:      A fire's alert as its run row holds it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The message a fire owes, which destinations still owe it and when to try next.

Destinations are held by name, so neither the row nor a reason ever carries a URL.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

# The first wait and the longest one. Each try doubles the wait before it.
_FIRST_WAIT = 60
_LONGEST_WAIT = 3600


class AlertStatus(StrEnum):
    """What a run shows for its alert."""

    WAITING = "waiting"
    SENT = "sent"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Miss:
    """Why a destination didn't get an alert.

    Attributes:
        reason: Fixed words that follow the destination's name.
        gone: Whether the destination is no longer configured, so it isn't tried again.
    """

    reason: str
    gone: bool = False


@dataclass(frozen=True, slots=True)
class RunAlert:
    """One fire's alert.

    Attributes:
        title: The message's title as first written.
        body: The message's body as first written.
        owed: The names of the destinations that haven't taken it.
        since: When it was first written, in epoch seconds.
        next_try: When it is due again, in epoch seconds.
        status: Waiting, sent or failed.
        tries: How many times it was tried.
        error: Why a destination last missed it.
        lost: The destinations given up on, each with why.
        row_tries: The tries its run row shows, which a rewrite must find there.
    """

    title: str
    body: str
    owed: tuple[str, ...]
    since: int
    next_try: int
    status: AlertStatus = AlertStatus.WAITING
    tries: int = 0
    error: str = ""
    lost: tuple[str, ...] = ()
    row_tries: int = 0

    def started(self, now: int, limit: int) -> RunAlert:
        """The alert as a try begins, due again after a wait that ends no later than *limit*."""
        # The exponent stops growing long after the cap holds.
        wait = min(_FIRST_WAIT * 2 ** min(self.tries, 16), _LONGEST_WAIT)
        return replace(self, tries=self.tries + 1, next_try=min(now + wait, self.since + limit))

    def taken_by(self, name: str) -> RunAlert:
        """The alert once destination *name* has it."""
        return replace(self, owed=tuple(owed for owed in self.owed if owed != name))

    def dropped(self, reason: str) -> RunAlert:
        """The alert given up on as a whole."""
        return replace(self, status=AlertStatus.FAILED, owed=(), error=reason)

    def ended(self, misses: Mapping[str, Miss], now: int, limit: int) -> RunAlert:
        """The alert after a try in which *misses* didn't get it, by destination name.

        It waits while a destination is owed and *limit* seconds haven't passed since it
        was written. One given up on, or still owed past that, leaves it failed.
        """
        owed = tuple(name for name, miss in misses.items() if not miss.gone)
        lost = self.lost + tuple(
            f"{name} {miss.reason}" for name, miss in misses.items() if miss.gone
        )
        missing = [*lost, *(f"{name} {misses[name].reason}" for name in owed)]
        if owed and now < self.since + limit:
            status = AlertStatus.WAITING
        else:
            status = AlertStatus.FAILED if owed or lost else AlertStatus.SENT
        return replace(
            self,
            owed=owed,
            lost=lost,
            status=status,
            error="; ".join(missing) or self.error,
        )

    def columns(self) -> dict[str, str | int]:
        """The run row's alert columns. Only a waiting alert keeps its message."""
        owed = ""
        if self.status is AlertStatus.WAITING:
            owed = json.dumps(
                {
                    "title": self.title,
                    "body": self.body,
                    "owed": self.owed,
                    "since": self.since,
                    "next_try": self.next_try,
                    "lost": self.lost,
                }
            )
        return {
            "alert_status": self.status.value,
            "alert_tries": self.tries,
            "alert_error": self.error,
            "alert_owed": owed,
        }

    @classmethod
    def waiting(cls, tries: int, error: str, owed: str) -> RunAlert:
        """The waiting alert a run row's ``alert_tries``, ``alert_error`` and ``alert_owed`` hold."""
        kept = json.loads(owed)
        return cls(
            title=kept["title"],
            body=kept["body"],
            owed=tuple(kept["owed"]),
            since=int(kept["since"]),
            next_try=int(kept["next_try"]),
            tries=tries,
            error=error,
            lost=tuple(kept["lost"]),
            row_tries=tries,
        )
