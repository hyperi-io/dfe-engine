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

A delivery failure is logged, never raised. The fire's rows and its watermark are
already committed, and failing the fire would re-run the window and write the same
rows again. The message is written once and each destination owed it is sent it by
name, so the run row holds what is left without holding a URL.
"""

import hashlib
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import apprise
from scalo.logger import logger

from dfe_engine.hunts.alert import (
    AlertConfig,
    AlertDestinationRegistry,
    AlertDispatcher,
    build_alert_config,
    is_destination_name,
)
from dfe_engine.hunts.hunt_spec import HuntSpec
from dfe_engine.hunts.rule_model import SEVERITY_ORDER
from dfe_engine.hunts.run_alert import MOST_NAMED, Miss, Reason, RunAlert

# A channel has no name, so it is owed by its place in its list and a digest of its URL.
_HUNT_CHANNEL = "hunt channel"
_GLOBAL_CHANNEL = "global channel"
# Text that can't be a destination's name may be a URL, so it is shown the same way.
_NOT_A_NAME = "hunt destination"

# The HTTP status as Apprise's webhook services log a refusal.
_STATUS = re.compile(r"error=(\d{3})\b")

# How Apprise's services log a connection that was refused, dropped or timed out.
_NO_ANSWER = re.compile(r"connection (error|timeout)|exception( received|:)", re.IGNORECASE)

_TOO_MANY_REQUESTS = 429

DispatcherFactory = Callable[[AlertConfig], AlertDispatcher]
"""Builds the dispatcher for one config."""


class MatchNotifier:
    """Writes a fire's alert and sends it to one destination at a time.

    Destinations are resolved on every send, so one added, changed or disabled through
    the API takes effect without a runner restart.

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

    def compose(
        self,
        spec: HuntSpec,
        rows_written: int,
        matched: Mapping[str, int] | None,
        now: int,
    ) -> RunAlert | None:
        """The fire's alert, if the hunt asks for one and the fire found something.

        Args:
            spec: The hunt that fired.
            rows_written: Rows the fire wrote across its statements.
            matched: How many records each rule matched, by rule id.
            now: When it is written, in epoch seconds.

        Returns:
            The alert and who is owed it, or None when there is nothing to send.
        """
        if rows_written <= 0 or not (spec.alerts or self._global_channels):
            return None
        try:
            owed = self._owed(spec)
            if not owed:
                logger.warning("hunt alerts resolve to no destination", hunt_id=spec.hunt_id)
                return None
            # The message needs no URL, and only a config with channels is built.
            block = {**spec.alerts, "destinations": [], "channels": list(owed)}
            config = build_alert_config({"alerts": block})
            if config is None:
                return None
            rules = _matched_rules(spec, matched or {})
            message = self._dispatcher_factory(config).message(
                hunt_name=spec.hunt_id,
                customer=", ".join(spec.customers or ["none named"]),
                rule_name=_cut([rule.name for rule in rules], ", "),
                result_count=rows_written,
                severity=rules[0].severity if rules else "",
                matches=_cut([str(rule) for rule in rules], "\n"),
            )
        except Exception as exc:
            logger.error("hunt alert not written", hunt_id=spec.hunt_id, error=str(exc))
            return None
        if message is None:
            return None
        title, body = message
        return RunAlert(title=title, body=body, owed=owed, since=now, next_try=now)

    def compose_auto_disabled(self, spec: HuntSpec, reason: str, now: int) -> RunAlert | None:
        """The alert that says the runner stopped the hunt, and how to bring it back.

        Unconditional, unlike a match notification: a detection that no longer runs
        is the thing alerting exists to surface. The hunt's own destinations and the
        global channels are owed it.

        Args:
            spec: The hunt the runner stopped.
            reason: The error category and code that tripped it.
            now: When it is written, in epoch seconds.

        Returns:
            The alert, or None when the hunt has nowhere to send it.
        """
        owed = self._owed(spec)
        if not owed:
            logger.warning("hunt auto-disabled with no alert destination", hunt_id=spec.hunt_id)
            return None
        title = f"DFE hunt {spec.hunt_id} auto-disabled"
        body = (
            f"The hunt runner stopped {spec.hunt_id} after repeated ClickHouse resource-limit "
            f"failures ({reason}). It fires nothing until re-enabled: "
            f"PUT /api/v1/hunts/{spec.hunt_id} with enabled true."
        )
        return RunAlert(title=title, body=body, owed=owed, since=now, next_try=now, notice=True)

    def send(
        self, name: str, alerts: Mapping[str, Any] | None, title: str, body: str
    ) -> Miss | None:
        """Send one message to the destination *name*.

        Args:
            name: A destination's name, or a channel's as the alert holds it.
            alerts: The hunt's ``alerts`` block as it is now, or None where it couldn't
                be read.
            title: The message's title.
            body: The message's body.

        Returns:
            None once the destination took it, else why it didn't, in words that hold
            no URL.
        """
        url, miss = self._url_of(name, alerts)
        if miss is not None:
            return miss
        try:
            # Apprise's own words name the host, so only the status is read out of them.
            with apprise.LogCapture(level=logging.WARNING) as said:
                sent = self._dispatcher_factory(AlertConfig(channels=[url])).send(title, body)
        except Exception as exc:
            logger.error("hunt alert send failed", destination=name, error=type(exc).__name__)
            return Miss(Reason.REFUSED)
        if sent:
            return None
        words = said.getvalue()
        if status := _STATUS.search(words):
            code = int(status[1])
            return Miss(f"answered {code}", down=code >= 500 or code == _TOO_MANY_REQUESTS)
        if _NO_ANSWER.search(words):
            return Miss(Reason.SILENT, down=True)
        return Miss(Reason.REFUSED)

    def unsendable(self, name: str, alerts: Mapping[str, Any] | None) -> Miss | None:
        """Why nothing can be sent to *name* as it is configured now, or None."""
        return self._url_of(name, alerts)[1]

    def _owed(self, spec: HuntSpec) -> tuple[str, ...]:
        """The names of the destinations the hunt's alert goes to, one for each URL."""
        names: list[str] = []
        urls: set[str] = set()
        listed = _names(spec.alerts)
        for name in dict.fromkeys(listed):
            if self._registry is None:
                logger.warning("hunt names destinations but no registry", hunt_id=spec.hunt_id)
                break
            if not is_destination_name(name):
                names.append(f"{_NOT_A_NAME} {listed.index(name) + 1} ({_digest(name)})")
                continue
            try:
                destination = self._registry.get(name)
            except Exception as exc:  # it may read by a later try, so it stays owed
                logger.warning(
                    "alert destination not read", destination=name, error=type(exc).__name__
                )
                names.append(name)
                continue
            if destination.enabled and destination.url not in urls:
                urls.add(destination.url)
                names.append(name)
        for kind, channels in (
            (_HUNT_CHANNEL, spec.alerts.get("channels")),
            (_GLOBAL_CHANNEL, self._global_channels),
        ):
            for place, url in _text_channels(channels):
                if url not in urls:
                    urls.add(url)
                    names.append(f"{kind} {place} ({_digest(url)})")
        return tuple(names)

    def _url_of(self, name: str, alerts: Mapping[str, Any] | None) -> tuple[str, Miss | None]:
        """The URL *name* stands for now, or why there is none."""
        if name.startswith((f"{_HUNT_CHANNEL} ", f"{_GLOBAL_CHANNEL} ")):
            if name.startswith(_GLOBAL_CHANNEL):
                channels = self._global_channels
            elif alerts is not None:
                channels = alerts.get("channels")
            else:
                return "", Miss(Reason.UNREAD)
            # Matched on the digest, so a channel that moved in its list is still the same one.
            for _, url in _text_channels(channels):
                if name.endswith(f"({_digest(url)})"):
                    return url, None
            is_global = name.startswith(_GLOBAL_CHANNEL)
            return "", Miss(Reason.UNCONFIGURED if is_global else Reason.OFF_HUNT, gone=True)
        if name.startswith(f"{_NOT_A_NAME} "):
            if alerts is None:
                return "", Miss(Reason.UNREAD)
            if any(name.endswith(f"({_digest(text)})") for text in _names(alerts)):
                return "", Miss(Reason.NOT_FOUND)
            return "", Miss(Reason.OFF_HUNT, gone=True)
        if alerts is not None and name not in _names(alerts):
            return "", Miss(Reason.OFF_HUNT, gone=True)
        if self._registry is None:
            return "", Miss(Reason.NOT_FOUND, gone=True)
        try:
            destination = self._registry.get(name)
        except KeyError:
            # A mirrored Secret can reach the runner late, so a name the hunt still has is kept.
            return "", Miss(Reason.NOT_FOUND)
        except Exception as exc:
            logger.warning("alert destination not read", destination=name, error=type(exc).__name__)
            return "", Miss(Reason.UNREAD)
        if not destination.enabled:
            return "", Miss(Reason.DISABLED, gone=True)
        return destination.url, None


def _names(alerts: Mapping[str, Any]) -> list[str]:
    names = alerts.get("destinations")
    if not isinstance(names, list):
        names = [names] if names else []
    return [str(name) for name in names]


def _text_channels(channels: object) -> list[tuple[int, str]]:
    """Each channel that is text, with its place in the list."""
    if not isinstance(channels, list):
        if channels:
            logger.warning("alert channels are not a list", found=type(channels).__name__)
        return []
    return [(place, url) for place, url in enumerate(channels, 1) if isinstance(url, str)]


def _digest(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:8]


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
    more = len(entries) - MOST_NAMED
    listed = between.join(entries[:MOST_NAMED])
    return f"{listed}{between}and {more} more" if more > 0 else listed


def alerts_block(definition: dict[str, Any]) -> dict[str, Any]:
    """The hunt YAML's ``alerts`` mapping, or empty when it is absent or not a mapping."""
    alerts = definition.get("alerts")
    return alerts if isinstance(alerts, dict) else {}
