#  Project:      dfe-engine
#  File:         tests/support/recording_metrics.py
#  Purpose:      A metrics manager that records instead of exporting
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""scalo's metrics surface, recording every observation to a list.

``HuntRunnerMetrics`` is built over scalo's ``MetricsManager``, which stands up an
OTel meter provider and a periodic exporter. These tests want the REAL
``HuntRunnerMetrics`` - the instruments it registers and the values it records -
with neither of those, so they hand it this instead.

The namespace (``dfe_``) is applied by scalo's own manager, so the names seen here
are the bare ones this package asks for.
"""

import copy
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Observation:
    """One recorded observation: which instrument, which labels, what value."""

    metric: str
    labels: dict[str, str]
    op: str
    value: float


class _Instrument:
    """A counter, gauge or histogram with the prometheus-style surface scalo exposes."""

    def __init__(
        self,
        name: str,
        records: list[Observation],
        labels: dict[str, str] | None = None,
    ) -> None:
        self._name = name
        self._records = records
        self._labels = labels or {}

    def labels(self, **labels: Any) -> _Instrument:
        return _Instrument(self._name, self._records, labels)

    def inc(self, amount: float = 1) -> None:
        self._records.append(Observation(self._name, self._labels, "inc", amount))

    def observe(self, value: float) -> None:
        self._records.append(Observation(self._name, self._labels, "observe", value))

    def set(self, value: float) -> None:
        self._records.append(Observation(self._name, self._labels, "set", value))


class RecordingManager:
    """Stands in for ``scalo.metrics.MetricsManager``."""

    def __init__(self) -> None:
        self.app_name = "dfe-hunt-runner"
        self.registered: list[tuple[str, str]] = []
        self.observations: list[Observation] = []
        self.metric_prefix = ""

    def scoped(self, prefix: str) -> RecordingManager:
        """Return a view adding ``prefix_`` to the namespace, sharing the records."""
        if not prefix:
            return self
        view = copy.copy(self)
        view.metric_prefix = f"{self.metric_prefix}_{prefix}" if self.metric_prefix else prefix
        return view

    def counter(self, name: str, description: str, labels: list[str] | None = None) -> _Instrument:
        return self._register("counter", name)

    def gauge(self, name: str, description: str, labels: list[str] | None = None) -> _Instrument:
        return self._register("gauge", name)

    def histogram(
        self,
        name: str,
        description: str,
        labels: list[str] | None = None,
        buckets: tuple[float, ...] | None = None,
    ) -> _Instrument:
        return self._register("histogram", name)

    def observable_gauge(
        self, name: str, description: str, callback: Callable[[], float | None]
    ) -> bool:
        prefixed = f"{self.metric_prefix}_{name}" if self.metric_prefix else name
        self.registered.append(("observable_gauge", prefixed))
        return True

    def _register(self, kind: str, name: str) -> _Instrument:
        self.registered.append((kind, name))
        return _Instrument(name, self.observations)

    def observed(self, metric: str) -> list[Observation]:
        """Every observation recorded against one instrument, in order."""
        return [o for o in self.observations if o.metric == metric]
