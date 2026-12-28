#  Project:      dfe-engine
#  File:         feeds/trial.py
#  Purpose:      What the pass asks of whatever counts a rule's matches
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A trial counts what a condition would have matched, a day at a time, and alerts nobody."""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from dfe_engine.feeds.types import SourceView


class TrialUnavailableError(RuntimeError):
    """Nothing can be counted at present, so the pass stops and a later one goes on."""


@dataclass(frozen=True, slots=True)
class Condition:
    """What a rule file says the rule tests.

    Attributes:
        block: Its ``bound_condition``.
        where_clause: The same as SQL, which the hunt runner runs where either was edited.
    """

    block: Mapping[str, Any]
    where_clause: str


@dataclass(frozen=True, slots=True)
class DayCounts:
    """One day's counts.

    Attributes:
        matches: Per rule version, the matches of each tenant id that had any.
        failed: Per rule version, why each tenant id it wasn't counted for has no count.
    """

    matches: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    failed: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


class Trials(Protocol):
    """Counts rules against what a source holds."""

    def ready(self, source: SourceView, tenants: Collection[str]) -> frozenset[str]:
        """The tenant ids of *tenants* with an event in *source* a day old.

        Raises:
            TrialUnavailableError: The source can't be read at present.
        """
        ...

    def count(
        self,
        rules: Mapping[str, Condition],
        source: SourceView,
        tenants: Sequence[str],
        day: date,
        *,
        check: Callable[[], None],
    ) -> DayCounts:
        """What each condition of *rules*, by version, matched on *day*.

        *check* runs before each statement, and what it raises ends the count.

        Raises:
            TrialUnavailableError: The source can't be read at present.
        """
        ...
