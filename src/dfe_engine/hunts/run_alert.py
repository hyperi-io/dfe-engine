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
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

# The first wait and the longest one. Each try doubles the wait before it.
_FIRST_WAIT = 60
_LONGEST_WAIT = 3600

MOST_NAMED = 10
"""The rules one message names, and the messages one alert joins, before the rest are counted."""


class AlertStatus(StrEnum):
    """What a run shows for its alert."""

    WAITING = "waiting"
    SENT = "sent"
    FAILED = "failed"


class Reason(StrEnum):
    """The fixed words for why an alert didn't arrive, besides an HTTP status."""

    REFUSED = "did not take it"
    SILENT = "did not answer"
    UNCONFIGURED = "is no longer configured"
    OFF_HUNT = "is no longer on the hunt"
    NOT_FOUND = "was not found"
    UNREAD = "could not be read"
    DISABLED = "is disabled"
    HUNT_DELETED = "the hunt was deleted"


_REASONS = re.compile("|".join([*map(re.escape, Reason), r"answered \d{3}"]))


def reasons_alone(error: str) -> str:
    """The fixed words in *error*, without the destination names they follow."""
    return "; ".join(dict.fromkeys(_REASONS.findall(error)))


@dataclass(frozen=True, slots=True)
class Miss:
    """Why a destination didn't get an alert.

    Attributes:
        reason: Fixed words that follow the destination's name.
        gone: Whether the destination is no longer configured, so it isn't tried again.
        down: Whether it would have missed any message, so it is sent no other this tick.
    """

    reason: str
    gone: bool = False
    down: bool = False


@dataclass(frozen=True, slots=True)
class RunAlert:
    """One fire's alert.

    Attributes:
        title: The message's title as first written.
        body: The message's body as first written, then those joined to it.
        owed: The names of the destinations that haven't taken it.
        since: When it was first written, in epoch seconds.
        next_try: When it is due again, in epoch seconds.
        status: Waiting, sent or failed.
        tries: How many times it was tried.
        waits: How many waits it has begun, which sets how long the next one is.
        error: Why a destination last missed it.
        lost: The destinations given up on, each with why.
        row_tries: The tries its run row shows, which a rewrite must find there.
        joins: How many later messages joined it, which a rewrite must find there too.
        cut: How many of those the body leaves out.
        notice: Whether it says the runner stopped the hunt, so it is never left out.
        began: When this try of it began, in epoch seconds, which its row doesn't hold.
    """

    title: str
    body: str
    owed: tuple[str, ...]
    since: int
    next_try: int
    status: AlertStatus = AlertStatus.WAITING
    tries: int = 0
    waits: int = 0
    error: str = ""
    lost: tuple[str, ...] = ()
    row_tries: int = 0
    joins: int = 0
    cut: int = 0
    notice: bool = False
    began: int = 0

    @property
    def text(self) -> str:
        """The body as it is sent, with the messages left out of it counted."""
        if not self.cut:
            return self.body
        return f"{self.body}\n\nand {self.cut} more from later tries of this run"

    def started(self, now: int, limit: int) -> RunAlert:
        """The alert as a try begins, due again after a wait that ends no later than *limit*."""
        return replace(self._waiting_on(now, limit), tries=self.tries + 1, began=now)

    def put_off(self, misses: Mapping[str, Miss], now: int, limit: int) -> RunAlert:
        """The alert with no try made, as every destination owed it is in *misses*.

        It is due again after the wait a try would have begun, and past *limit* it ends.
        """
        return self.ended(misses, now, limit)._waiting_on(now, limit)

    def joined(self, later: RunAlert) -> RunAlert:
        """This alert and *later* in one message, owed to the destinations of both.

        A fire that keeps failing joins again at each try, so the first alert's start
        stands and past ``MOST_NAMED`` messages the rest are counted.
        """
        title, body, cut = self.title, self.body, self.cut
        if later.notice or self.joins + 1 < MOST_NAMED:
            title = title if later.title in title else f"{title}; {later.title}"
            body = f"{body}\n\n{later.body}"
        else:
            cut += 1
        return replace(
            later,
            title=title,
            body=body,
            owed=tuple(dict.fromkeys(self.owed + later.owed)),
            since=self.since,
            tries=self.tries,
            error=self.error,
            lost=self.lost,
            joins=self.joins + 1,
            cut=cut,
        )

    def _waiting_on(self, now: int, limit: int) -> RunAlert:
        # The exponent stops growing long after the cap holds.
        wait = min(_FIRST_WAIT * 2 ** min(self.waits, 16), _LONGEST_WAIT)
        return replace(self, waits=self.waits + 1, next_try=min(now + wait, self.since + limit))

    def taken_by(self, name: str) -> RunAlert:
        """The alert once destination *name* has it."""
        return replace(self, owed=tuple(owed for owed in self.owed if owed != name))

    def dropped(self, reason: str) -> RunAlert:
        """The alert given up on as a whole."""
        return replace(self, status=AlertStatus.FAILED, owed=(), error=reason)

    def ended(
        self, misses: Mapping[str, Miss], now: int, limit: int, untried: Sequence[str] = ()
    ) -> RunAlert:
        """The alert after a try in which *misses* didn't get it, by destination name.

        It waits while a destination is owed and *limit* seconds haven't passed since it
        was written. One given up on, or missed past that, leaves it failed. The *untried*
        had no turn, so they stay owed whatever the time and go first at the next try.
        """
        past = now >= self.since + limit
        missed = [name for name, miss in misses.items() if not (miss.gone or past)]
        lost = self.lost + tuple(
            f"{name} {miss.reason}" for name, miss in misses.items() if miss.gone or past
        )
        missing = [*lost, *(f"{name} {misses[name].reason}" for name in missed)]
        owed = (*untried, *missed)
        if owed:
            status = AlertStatus.WAITING
        else:
            status = AlertStatus.FAILED if lost else AlertStatus.SENT
        return replace(
            self,
            owed=owed,
            lost=lost,
            status=status,
            error="; ".join(missing) or (self.error if owed else ""),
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
                    "waits": self.waits,
                    "lost": self.lost,
                    "joins": self.joins,
                    "cut": self.cut,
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
            waits=int(kept["waits"]),
            error=error,
            lost=tuple(kept["lost"]),
            row_tries=tries,
            joins=int(kept["joins"]),
            cut=int(kept["cut"]),
        )
