#  Project:      dfe-engine
#  File:         hunts/delivery.py
#  Purpose:      Send a completed fire's matches to the hunt's alert destinations
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Deliver a completed hunt fire to the destinations its ``alerts`` block names.

One message per fire that wrote rows, however many rows it wrote, so a flood of
matches is one notification and not thousands. The triggers see ``result_count``
only: the runner never reads the matched rows back, so a trigger over a row field
does not fire here.

A delivery failure is logged and counted, never raised. The fire's rows and its
watermark are already committed, and failing the fire would re-run the window
and write the same rows again.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from scalo.logger import logger

from dfe_engine.hunts.alert import (
    AlertConfig,
    AlertDestinationRegistry,
    AlertDispatcher,
    build_alert_config,
)
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.rule_model import SEVERITY_ORDER

_MOST_NAMED = 10

DispatcherFactory = Callable[[AlertConfig], AlertDispatcher]
"""Builds the dispatcher for one fire's config."""


class MatchNotifier:
    """Resolves a hunt's alert destinations and sends one notification per fire.

    Destinations are resolved on every fire, so one added or disabled through the
    API takes effect without a runner restart.

    Args:
        registry: The named destinations a hunt's ``alerts.destinations`` refers to.
        global_channels: Apprise URLs applied to every hunt (``hunts.alert_channels``).
        dispatcher_factory: Builds the dispatcher for a config. Defaults to Apprise.
    """

    def __init__(
        self,
        registry: AlertDestinationRegistry | None = None,
        global_channels: list[str] | None = None,
        dispatcher_factory: DispatcherFactory = AlertDispatcher,
    ) -> None:
        self._registry = registry
        self._global_channels = global_channels or []
        self._dispatcher_factory = dispatcher_factory

    def notify(
        self, spec: HuntSpec, rows_written: int, matched: Mapping[str, int] | None = None
    ) -> bool:
        """Send the fire's notification if the hunt asks for one and the fire found something.

        Args:
            spec: The hunt that fired.
            rows_written: Rows the fire wrote across its statements.
            matched: How many records each rule matched, by rule id.

        Returns:
            True when a notification was sent.
        """
        if rows_written <= 0 or not (spec.alerts or self._global_channels):
            return False
        try:
            config = build_alert_config(
                {"alerts": spec.alerts},
                global_channels=self._global_channels,
                destination_registry=self._registry,
            )
            if config is None:
                logger.warning("hunt alerts resolve to no destination", hunt_id=spec.hunt_id)
                return False
            rules = _matched_rules(spec, matched or {})
            return self._dispatcher_factory(config).evaluate_and_send(
                hunt_name=spec.hunt_id,
                customer=", ".join(spec.customers or ["none named"]),
                rule_name=_cut([rule.name for rule in rules], ", "),
                result_count=rows_written,
                severity=rules[0].severity if rules else "",
                matches=_cut([str(rule) for rule in rules], "\n"),
            )
        except Exception as exc:
            logger.error("hunt alert delivery failed", hunt_id=spec.hunt_id, error=str(exc))
            return False

    def notify_auto_disabled(self, spec: HuntSpec, reason: str) -> bool:
        """Tell the hunt's destinations the runner stopped it, and how to bring it back.

        Unconditional, unlike a match notification: a detection that no longer runs
        is the thing alerting exists to surface. The hunt's own destinations and the
        global channels receive it.

        Args:
            spec: The hunt the runner stopped.
            reason: The error category and code that tripped it.

        Returns:
            True when the alert was sent.
        """
        if not (spec.alerts or self._global_channels):
            logger.warning("hunt auto-disabled with no alert destination", hunt_id=spec.hunt_id)
            return False
        try:
            config = build_alert_config(
                {"alerts": spec.alerts},
                global_channels=self._global_channels,
                destination_registry=self._registry,
            )
            if config is None:
                logger.warning("hunt alerts resolve to no destination", hunt_id=spec.hunt_id)
                return False
            title = f"DFE hunt {spec.hunt_id} auto-disabled"
            body = (
                f"The hunt runner stopped {spec.hunt_id} after repeated ClickHouse resource-limit "
                f"failures ({reason}). It fires nothing until re-enabled: "
                f"PUT /api/v1/hunts/{spec.hunt_id} with enabled true."
            )
            return self._dispatcher_factory(config).send(title, body)
        except Exception as exc:
            logger.error("auto-disable alert delivery failed", hunt_id=spec.hunt_id, error=str(exc))
            return False


@dataclass(frozen=True, slots=True)
class _MatchedRule:
    name: str
    severity: str
    count: int

    def __str__(self) -> str:
        return f"- {self.severity + ': ' if self.severity else ''}{self.name} ({self.count})"


def _matched_rules(spec: HuntSpec, matched: Mapping[str, int]) -> list[_MatchedRule]:
    """The rules that matched as a person knows them, the most severe first."""
    known = {
        statement.rule_id: (
            statement.summary_params.get("dfe_rule_name", ""),
            statement.summary_params.get("dfe_severity", ""),
        )
        for statement in spec.queries
    }
    for group in spec.batches:
        known |= {rule_id: (rule.name, rule.severity) for rule_id, rule in group.rules.items()}
    rules = []
    for rule_id, count in matched.items():
        name, severity = known.get(rule_id, ("", ""))
        # A title is one line of the message, whatever its rule file holds.
        name = " ".join(name.split()) or rule_id
        rules.append(_MatchedRule(name=name, severity=severity.lower(), count=count))
    return sorted(rules, key=lambda r: (-SEVERITY_ORDER.get(r.severity, -1), -r.count, r.name))


def _cut(entries: list[str], between: str) -> str:
    """The entries as one text, cut to the first ones where there are many."""
    more = len(entries) - _MOST_NAMED
    listed = between.join(entries[:_MOST_NAMED])
    return f"{listed}{between}and {more} more" if more > 0 else listed


def alerts_block(definition: dict[str, Any]) -> dict[str, Any]:
    """The hunt YAML's ``alerts`` mapping, or empty when it is absent or not a mapping."""
    alerts = definition.get("alerts")
    return alerts if isinstance(alerts, dict) else {}
