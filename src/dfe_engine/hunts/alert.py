"""Hunt alert dispatcher -- send notifications when hunts produce results.

Uses Apprise (https://github.com/caronc/apprise) for multi-channel
notification dispatch. Supports Slack, email, PagerDuty, Teams, and 90+
other services via URL-based configuration.

Alert destinations are defined once and referenced by name:

    # Register a destination through the engine API, its URL kept in the secrets backend
    registry.add(AlertDestination(
        name="slack-dfe-alerts",
        url="slack://TokenA/TokenB/TokenC/#alerts",
        description="DFE alerts -> #dfe-alerts",
    ))

    # Hunt YAML references by name -- CEL trigger syntax
    alerts:
      destinations:
        - slack-dfe-alerts
      triggers:
        - when: "result_count > 0"
        - when: "result_count >= 10"

Triggers are CEL expressions evaluated against ``result_count``, the rows the
fire wrote:
- "result_count > 0" -- fire when any result rows are returned
- "result_count >= 10" -- fire when result count meets a threshold

The hunt runner passes the count only, so a trigger on a row field such as
``severity`` never fires there. ``AlertDispatcher.message`` merges each
row of a ``results`` list into the context for a caller that holds the rows.
"""

import builtins
import json
from pathlib import Path
from typing import Any

import apprise
from pydantic import BaseModel, ConfigDict, Field, field_validator
from scalo.expression import (
    evaluate_condition,
)
from scalo.expression import (
    validate as validate_expression,
)
from scalo.logger import logger
from scalo.outbound import BlockedUrlError
from scalo.secrets import SecretsError, SecretsManager

from dfe_engine.kube_health import kube_health
from dfe_engine.names import MAX_NAME_LENGTH, VALID_NAME
from dfe_engine.outbound_url import confine_apprise_url
from dfe_engine.secrets import (
    MIRROR_PROVIDER,
    DfeSecrets,
    SecretNameHeldError,
    mirror_put,
    mirror_remove,
)
from dfe_engine.text_template import render_template
from dfe_engine.yaml_utils import contained_yaml_file, yaml_dump

# -- Destination Registry ------------------------------------------


class AlertDestinationNameError(ValueError):
    """A destination name no secrets backend or destinations directory can hold."""


DESTINATION_NAME_RULE = (
    "a letter or digit, then letters, digits, '.', '_' or '-', "
    f"at most {MAX_NAME_LENGTH} characters"
)
"""What a destination name must be, worded for a refusal."""

DESTINATION_SECRETS_DIR = "alert-destinations"
"""The secrets path each destination is stored under, as ``alert-destinations/<name>``."""


def is_destination_name(name: str) -> bool:
    """Whether *name* can name a destination.

    The name is a secret name on every backend (AWS allows no space, a file no '/') and a
    file stem in the destinations directory, so it takes the store-name rule.

    Args:
        name: The destination name, often straight off a request.

    Returns:
        True when *name* matches :data:`DESTINATION_NAME_RULE`.
    """
    return VALID_NAME.match(name) is not None


def destination_secret_path(name: str) -> str:
    """The secrets path holding destination *name*'s URL and enabled flag."""
    return f"{DESTINATION_SECRETS_DIR}/{name}"


def _secret_value(destination: AlertDestination) -> str:
    """The JSON a destination's secret and mirror key hold: its URL and enabled flag."""
    return json.dumps({"url": destination.url, "enabled": destination.enabled})


class UnreadableDestinationError(SecretsError):
    """A destination's secret was read and holds no destination."""


def _stored(store: Any, name: str) -> dict[str, Any] | None:
    """The stored document for *name*. A name the store refuses to look up holds nothing."""
    try:
        return store.get(name)
    except ValueError:
        return None


class AlertDestination(BaseModel):
    """A named alert destination (Apprise URL with metadata)."""

    name: str = Field(..., description="Unique destination name (e.g. 'slack-dfe-alerts')")
    url: str = Field(..., description="Apprise notification URL")
    description: str = Field(default="", description="Human-readable description")
    enabled: bool = Field(default=True, description="Enable/disable this destination")
    hunt_name: str | None = Field(
        default=None,
        description="Hunt file stem when this destination is owned by a hunt (set via API)",
    )


class AlertDestinationRegistry:
    """Named alert destinations, each URL kept in the secrets backend.

    A destination's URL and enabled flag are one secret at
    :func:`destination_secret_path`, read by name, so the hunt runner needs the
    secrets backend and nothing of the engine's. With a ``directory`` the engine also
    keeps each destination's description and owning hunt there, one YAML file per
    destination, and that directory is the index :meth:`list` walks. With a ``mirror``
    every add and remove also brings that Kubernetes Secret into step with the whole
    index, keyed by name, for a runner that mounts it in place of reaching the
    engine's volume. With no ``secrets`` the registry holds destinations in memory.

    Usage:
        # Engine API: secrets plus the metadata directory it lists from
        registry = AlertDestinationRegistry(secrets=store, directory="/config/alerts")

        # Hunt runner: reads by name, lists nothing
        registry = AlertDestinationRegistry(secrets=store)

        url = registry.resolve("slack-dfe")

    Raises:
        ValueError: A ``directory`` or ``mirror`` was given with no ``secrets``, or a
            ``mirror`` with no ``directory`` to index what it copies.
    """

    def __init__(
        self,
        secrets: DfeSecrets | None = None,
        directory: str | None = None,
        mirror: SecretsManager | None = None,
    ) -> None:
        self._secrets = secrets
        self._store = None
        self._mirror = mirror
        self._memory: dict[str, AlertDestination] = {}

        if secrets is None and (directory or mirror is not None):
            raise ValueError("an alert destinations directory or mirror needs a secrets backend")
        if mirror is not None and not directory:
            raise ValueError("an alert destinations mirror needs the directory that indexes it")
        if directory and secrets is not None:
            from scalo.config import DirectoryConfigStore

            dir_path = Path(directory)
            dir_path.mkdir(parents=True, exist_ok=True)
            self._store = DirectoryConfigStore(directory=str(dir_path), refresh_interval=30)
            self._store.start()
            # A runner mounting this one directory of a file store needs it before any write.
            secrets.ensure_directory(DESTINATION_SECRETS_DIR)
            logger.info("alert destination metadata directory opened", directory=str(dir_path))

    def add(self, destination: AlertDestination) -> None:
        """Register a destination, overwriting one of the same name.

        The metadata is written before the secret, so a failed secret write leaves a
        destination that reads as absent rather than one no listing shows. The mirror
        is synced last and whole, so a refused mirror leaves the backend current and
        the next add or remove repairs every key it missed.

        Raises:
            AlertDestinationNameError: The name breaks :data:`DESTINATION_NAME_RULE`.
            SecretsError: The secrets backend or the mirror Secret refused the write.
        """
        if not is_destination_name(destination.name):
            raise AlertDestinationNameError(
                f"alert destination name {destination.name!r} must be {DESTINATION_NAME_RULE}"
            )
        if self._secrets is None:
            self._memory[destination.name] = destination
            return
        if self._store is not None:
            yaml_path = contained_yaml_file(self._store.directory, destination.name)
            if yaml_path is None:
                raise AlertDestinationNameError(
                    f"alert destination name {destination.name!r} resolves outside the "
                    "destinations directory"
                )
            metadata = destination.model_dump(
                include={"description", "hunt_name"}, exclude_none=True
            )
            yaml_dump(metadata, yaml_path)
            self._store.refresh()
        self._secrets.put(destination_secret_path(destination.name), _secret_value(destination))
        self.sync_mirror()

    def get(self, name: str) -> AlertDestination:
        """Get a destination by name.

        Raises:
            KeyError: No destination is stored under *name*.
            UnreadableDestinationError: The stored secret is not a destination.
        """
        if self._secrets is None:
            return self._memory[name]
        if not is_destination_name(name):
            raise KeyError(name)
        metadata = (_stored(self._store, name) if self._store is not None else None) or {}
        try:
            stored = self._secrets.get_or_none(destination_secret_path(name))
            if stored is None:
                raise KeyError(name)
            return AlertDestination.model_validate({**metadata, **json.loads(stored), "name": name})
        except (TypeError, ValueError) as exc:
            raise UnreadableDestinationError(
                f"alert destination {name!r} holds no readable destination"
            ) from exc

    def owner(self, name: str) -> str | None:
        """The hunt a destination was made for, or None. It never reads the secret."""
        if self._secrets is None:
            held = self._memory.get(name)
            return held.hunt_name if held is not None else None
        metadata = _stored(self._store, name) if self._store is not None else None
        return (metadata or {}).get("hunt_name")

    def resolve(self, name: str) -> str | None:
        """Resolve a destination name to its Apprise URL. Returns None if not found or disabled."""
        try:
            dest = self.get(name)
        except KeyError:
            return None
        if dest.enabled:
            return dest.url
        return None

    def remove(self, name: str) -> bool:
        """Remove a destination by name: the secret, then its mirror key, then its metadata.

        The metadata goes last, so a remove the mirror turned down is finished by the next.

        Returns:
            True when the secret or the metadata existed.

        Raises:
            SecretsError: The secrets backend or the mirror Secret refused the removal.
        """
        if self._secrets is None:
            return self._memory.pop(name, None) is not None
        if not is_destination_name(name):
            return False
        path = destination_secret_path(name)
        try:
            existed = self._secrets.exists(path)
        except UnicodeDecodeError:  # the backend decodes what it finds
            existed = True
        except SecretNameHeldError:  # deleted already, and its recovery window holds the name
            existed = False
        self._secrets.delete(path)
        self.sync_mirror()
        if self._store is not None:
            yaml_path = contained_yaml_file(self._store.directory, name)
            if yaml_path is not None and yaml_path.exists():
                yaml_path.unlink()
                existed = True
            self._store.refresh()
        return existed

    def sync_mirror(self) -> builtins.list[str]:
        """Bring the mirror Secret into step with the destinations the directory indexes.

        Writes each destination whose key holds something else and removes every key no
        destination has. The key of a destination that does not read is left alone. Every add
        and remove runs it, and so does engine startup, so a
        Secret recreated empty, or a write the mirror refused, is caught up by the next.
        Callers serialise it with the writes it follows, so an older snapshot never lands
        over a newer one.

        Returns:
            The keys written or removed, sorted. Empty with no mirror.

        Raises:
            SecretsError: The secrets backend or the mirror Secret refused.
        """
        if self._mirror is None:
            return []
        changed = []
        # Read first, so a backend that refuses is not counted against the Kubernetes API.
        readable, unreadable = self._read_indexed()
        wanted = {d.name: _secret_value(d) for d in readable}
        with kube_health().calling("alert_destination_mirror"):
            for name, value in wanted.items():
                if mirror_put(self._mirror, name, value.encode("utf-8")):
                    changed.append(name)
            for key in self._mirror.list_sync(provider=MIRROR_PROVIDER):
                if key not in {*wanted, *unreadable} and mirror_remove(self._mirror, key):
                    changed.append(key)
        if changed:
            logger.info("alert destinations brought into step in the mirror Secret", keys=changed)
        return sorted(changed)

    def list(self) -> builtins.list[AlertDestination]:
        """List the destinations the metadata directory indexes, or those held in memory.

        A registry reading by name alone (the hunt runner's) lists none. An index entry
        whose secret is gone or holds no destination is left out. Return annotation is ``builtins.list`` because
        this method named ``list`` shadows the builtin for the type checker.
        """
        if self._secrets is None:
            return list(self._memory.values())
        return self._read_indexed()[0]

    def _read_indexed(self) -> tuple[builtins.list[AlertDestination], set[str]]:
        """The destinations the metadata directory indexes, and the names of those that don't read."""
        readable: builtins.list[AlertDestination] = []
        unreadable: set[str] = set()
        for name in sorted(self._store.list_tables()) if self._store is not None else ():
            try:
                readable.append(self.get(name))
            # A store with a recovery window answers the second for a secret just deleted.
            except KeyError, SecretNameHeldError:
                logger.warning("alert destination metadata has no stored secret", name=name)
            except UnreadableDestinationError:
                logger.warning("alert destination secret holds no destination", name=name)
                unreadable.add(name)
        return readable, unreadable

    def resolve_many(self, names: builtins.list[str]) -> builtins.list[str]:
        """Resolve a list of destination names to Apprise URLs.

        Skips unknown or disabled destinations with a warning.
        """
        urls: list[str] = []
        for index, name in enumerate(names):
            url = self.resolve(name)
            if url:
                urls.append(url)
            elif is_destination_name(name):
                logger.warning(f"Alert destination '{name}' not found or disabled, skipping")
            else:
                # An address written in place of a name would show here.
                logger.warning("Alert destination is not a valid name, skipping", index=index)
        return urls

    def close(self) -> None:
        """Stop the metadata directory's background refresh thread, where there is one."""
        if self._store is not None:
            self._store.stop()

    def __len__(self) -> int:
        return len(self.list())

    def __contains__(self, name: str) -> bool:
        try:
            self.get(name)
        except KeyError:
            return False
        return True


# -- Trigger Models -----------------------------------------------


class AlertTrigger(BaseModel):
    """A CEL condition that triggers an alert.

    Examples::

        AlertTrigger(when="result_count > 0")
        AlertTrigger(when="result_count >= 10")
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    when: str = Field(..., description="CEL condition expression")

    @field_validator("when")
    @classmethod
    def _validate_when(cls, v: str) -> str:
        errors = validate_expression(v)
        if errors:
            raise ValueError("Invalid alert trigger expression")
        return v


class AlertConfig(BaseModel):
    """Alert configuration for a hunt or globally."""

    # An address can sit in the wrong field, and pydantic quotes a refused value in its error.
    model_config = ConfigDict(hide_input_in_errors=True)

    channels: list[str] = Field(default_factory=list, description="Apprise notification URLs")
    triggers: list[AlertTrigger] = Field(
        default_factory=list,
        description="Conditions that trigger alerts",
    )
    title_template: str = Field(
        default="DFE Hunt Alert: {hunt_name}",
        description="Notification title template",
    )
    body_template: str = Field(
        default=(
            "Hunt **{hunt_name}** detected **{result_count}** result(s) "
            "for customer **{customer}**.\n\n{matches}"
        ),
        description="Notification body template (Markdown)",
    )
    enabled: bool = Field(default=True, description="Enable/disable alerts")


# -- Dispatcher ----------------------------------------------------


class AlertDispatcher:
    """Evaluates triggers and dispatches alerts via Apprise.

    Usage:
        dispatcher = AlertDispatcher(alert_config)
        title, body = dispatcher.message(hunt_name, customer, rule_name, result_count)
        dispatcher.send(title, body)
    """

    def __init__(self, config: AlertConfig):
        self._config = config
        self._apprise: apprise.Apprise | None = None

    def _get_apprise(self) -> apprise.Apprise:
        """Lazy-init Apprise instance with configured channels.

        Each channel goes through the same check the API applies, because a channel
        written straight to the deploy repo never passed through the API.
        """
        if self._apprise is None:
            self._apprise = apprise.Apprise()
            for index, url in enumerate(self._config.channels):
                try:
                    confine_apprise_url(url, "alert channel")
                except BlockedUrlError as exc:
                    # The URL can hold a service credential, so only its position is logged.
                    logger.warning(f"Alert channel {index} skipped: {exc} ({exc.code})")
                    continue
                self._apprise.add(url)
        return self._apprise

    def message(
        self,
        hunt_name: str,
        customer: str,
        rule_name: str,
        result_count: int,
        results: list[dict[str, Any]] | None = None,
        group_context: dict[str, Any] | None = None,
        score: int = 50,
        severity: str = "",
        matches: str = "",
    ) -> tuple[str, str] | None:
        """The alert's title and body where a trigger matches the hunt results.

        Args:
            hunt_name: Name of the hunt.
            customer: Customer/org that was scanned.
            rule_name: Name of the rule that produced results.
            result_count: Number of result rows.
            results: Optional list of result dicts for field_value triggers.
            group_context: Optional dict with grouped alert details:
                group_fields (dict), match_count (int),
                first_seen (str), last_seen (str).
            score: The hunt's score, passed to the alert template context.
            severity: The highest severity among the rules that matched.
            matches: One line for each rule that matched. The rule name stands in for it.

        Returns:
            The title and body, or None when there is nothing to send.
        """
        if not self._config.enabled or not self._config.channels:
            return None

        if not self._config.triggers:
            return None

        if not self._should_fire(result_count, results):
            return None

        context = {
            "hunt_name": hunt_name,
            "customer": customer,
            "rule_name": rule_name,
            "result_count": result_count,
            "score": score,
            "severity": severity,
            "matches": matches or (f"Rule: {rule_name}" if rule_name else ""),
        }

        # Enrich with group context if available
        if group_context:
            context["match_count"] = group_context.get("match_count", result_count)
            context["first_seen"] = group_context.get("first_seen", "")
            context["last_seen"] = group_context.get("last_seen", "")
            group_fields = group_context.get("group_fields", {})
            context["group_fields"] = ", ".join(f"{k}={v}" for k, v in group_fields.items())

        title = render_template(self._config.title_template, context)
        body = render_template(self._config.body_template, context).rstrip()

        return title, body

    def _should_fire(self, result_count: int, results: list[dict[str, Any]] | None) -> bool:
        """Check if any trigger condition is met.

        Each trigger's ``when`` expression is evaluated via CEL against a
        context that always includes ``result_count``.  When ``results``
        are provided, each row is merged into the context so per-row
        field conditions (e.g. ``severity == "critical"``) work naturally.
        """
        base_context = {"result_count": result_count}

        for trigger in self._config.triggers:
            if results:
                # Per-row evaluation: merge each row with aggregate context
                for row in results:
                    ctx = {**base_context, **row}
                    if evaluate_condition(trigger.when, ctx):
                        return True
            else:
                # Aggregate-only evaluation
                if evaluate_condition(trigger.when, base_context):
                    return True

        return False

    def send(self, title: str, body: str) -> bool:
        """Send one notification to every destination, with no trigger evaluated."""
        return self._send(title, body)

    def _send(self, title: str, body: str) -> bool:
        """Send notification via Apprise. Returns True on success."""
        try:
            ap = self._get_apprise()
            result = ap.notify(title=title, body=body, body_format=apprise.NotifyFormat.MARKDOWN)
            if result:
                logger.info(f"Alert sent: {title}")
            else:
                logger.warning(f"Alert dispatch failed: {title}")
            return bool(result)
        except Exception as e:
            # Apprise errors can quote the channel URL and its credential, so only the type is logged.
            logger.error(f"Alert dispatch error: {type(e).__name__} sending {title}")
            return False


# -- Factory -------------------------------------------------------


def build_alert_config(
    hunt_data: dict,
    global_channels: list[str] | None = None,
    destination_registry: AlertDestinationRegistry | None = None,
) -> AlertConfig | None:
    """Build AlertConfig from hunt YAML data, resolving named destinations.

    Hunt YAML format::

        alerts:
          destinations:          # named refs -> resolved via registry
            - slack-dfe-alerts
            - pagerduty-oncall
          channels:              # raw Apprise URLs
            - mailto://...
          triggers:
            - when: "result_count > 0"

    Resolution order:
    1. Resolve destination names via registry -> Apprise URLs
    2. Append any raw channel URLs from hunt YAML
    3. Append global_channels (deduplicated)

    Returns None if no channels resolve.
    """
    alerts_section = hunt_data.get("alerts", {})
    if not isinstance(alerts_section, dict):
        return None

    channels: list[str] = []

    # Resolve named destinations via registry
    destination_names = alerts_section.get("destinations", [])
    # Compared with None: a registry reading by name lists nothing, so its len() is 0.
    if destination_names and destination_registry is not None:
        channels.extend(destination_registry.resolve_many(destination_names))
    elif destination_names:
        logger.warning(
            "Hunt references destinations but no registry provided", count=len(destination_names)
        )

    # Raw channel URLs (backward compat)
    raw_channels = alerts_section.get("channels", [])
    seen = set(channels)
    for ch in raw_channels:
        if ch not in seen:
            channels.append(ch)
            seen.add(ch)

    # Merge global channels (deduplicated)
    if global_channels:
        for ch in global_channels:
            if ch not in seen:
                channels.append(ch)
                seen.add(ch)

    if not channels:
        return None

    triggers_raw = alerts_section.get("triggers", [])
    triggers = [AlertTrigger.model_validate(t) for t in triggers_raw] if triggers_raw else []

    # Default: fire when any results are returned
    if not triggers:
        triggers = [AlertTrigger(when="result_count > 0")]

    return AlertConfig(
        channels=channels,
        triggers=triggers,
        title_template=alerts_section.get(
            "title_template", AlertConfig.model_fields["title_template"].default
        ),
        body_template=alerts_section.get(
            "body_template", AlertConfig.model_fields["body_template"].default
        ),
        enabled=alerts_section.get("enabled", True),
    )
