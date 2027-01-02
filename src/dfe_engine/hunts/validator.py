"""Validation for hunt configurations and the syntax they carry."""

from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from scalo.logger import logger

from dfe_engine.hunts.schedule import parse_interval

from ..clickhouse.quoting import plain_column_name, plain_source_name, plain_table_name
from ..yaml_utils import YAMLError, yaml_dump_string, yaml_load, yaml_load_string
from .customers import ORG_LISTS, orgs_of
from .rule_guard import refuse_direct_query
from .rule_names import missing_rules, rule_entries, rule_file, runs_feed_rule


def rule_source(source_db: str, source_table: str) -> str:
    """A rule's ``source_db`` and ``source_table`` as one reference, or "" when it names no table.

    Args:
        source_db: The rule's database, empty when it names none.
        source_table: The rule's table.

    Returns:
        ``database.table``, the bare table when there is no database, or "".
    """
    if not source_table:
        return ""
    return f"{source_db}.{source_table}" if source_db else source_table


class GeneratedRuleError(ValueError):
    """A hunt of a person's names a rule the engine wrote from a feed."""


class UnknownRuleError(ValueError):
    """A hunt names rules that no stored rule file backs.

    Attributes:
        missing: The rule names with no file, each once.
    """

    def __init__(self, missing: list[str]) -> None:
        """Name the rules in the message, which is what a caller shows."""
        self.missing = missing
        super().__init__(f"Not a stored rule: {', '.join(repr(name) for name in missing)}")


class HuntValidator:
    """A class that provides static methods for validating hunt configurations and related syntax."""

    @staticmethod
    def validate_hunt_configuration(
        hunt_data: dict,
        rules_dir: str | Path,
        checkpoint_timestamp_field: str | None,
        source_registry: Any = None,
        held_rules: Collection[str] | None = None,
        hunt_id: str = "",
    ):
        """Validates the hunt configuration for correctness.

        :param hunt_data: A dictionary containing hunt configuration.
        :param rules_dir: The directory holding each rule as ``{name}.yaml``, the
            file the hunt runner reads.
        :param checkpoint_timestamp_field: The timestamp field for checkpointing.
        :param source_registry: Optional SourceRegistry for validating source references.
        :param held_rules: None warns about a rule with no file, since a hunt may be
            drafted before its rules. A collection refuses one with
            :class:`UnknownRuleError`, except a rule it holds: the rules a stored hunt
            already names, so a hunt whose rule was deleted stays editable.
        :param hunt_id: The stored hunt's name, which a rule from a feed is checked
            against. Empty means a hunt a person wrote.
        """
        # The config body holds alert channel URLs, and an Apprise URL can carry a token.
        hunt = hunt_data.get("name") or hunt_data.get("display_name") or ""
        rules = hunt_data.get("rules")
        customers = hunt_data.get("customers")
        logger.info(
            "validating hunt",
            hunt=hunt,
            rules=len(rules) if isinstance(rules, list) else 0,
            customers=len(customers) if isinstance(customers, list) else 0,
        )

        HuntValidator._validate_yaml_structure(hunt_data)
        HuntValidator._validate_required_fields(hunt_data, checkpoint_timestamp_field)
        HuntValidator._validate_customers(hunt_data)
        HuntValidator._validate_rules(hunt_data, rules_dir, source_registry, held_rules, hunt_id)
        HuntValidator._validate_scheduling_fields(hunt_data)

        logger.info("hunt validated", hunt=hunt)

    @staticmethod
    def _validate_yaml_structure(hunt_data: dict) -> None:
        """Validate the YAML structure of hunt data."""
        try:
            yaml_load_string(yaml_dump_string(hunt_data))
        except YAMLError as e:
            raise ValueError(f"Invalid YAML structure: {e}") from e

    @staticmethod
    def _validate_required_fields(hunt_data: dict, checkpoint_timestamp_field: str | None) -> None:
        """Validate required fields in hunt configuration."""
        if "log_buffer" not in hunt_data:
            raise ValueError("Missing 'log_buffer' in hunt configuration.")

        log_buffer = hunt_data.get("log_buffer")
        if not isinstance(log_buffer, int) or log_buffer <= 0:
            raise ValueError(
                f"Invalid 'log_buffer' value: {log_buffer}. It should be a positive integer."
            )

        # Optional: the rule's query carries its own target. Present means non-empty.
        global_target_table_name = hunt_data.get("global_target_table_name")
        if global_target_table_name is not None:
            if (
                not isinstance(global_target_table_name, str)
                or not global_target_table_name.strip()
            ):
                raise ValueError(
                    "Invalid 'global_target_table_name'. It should be a non-empty string."
                )
            HuntValidator._validate_table_name(
                "'global_target_table_name'", global_target_table_name
            )

        # The runner reads a rule's 'source_table_name', then the rule's own table, else the hunt's 'global_source_table_name'.
        global_source_table_name = hunt_data.get("global_source_table_name")
        has_source_ref = any(r.get("source_table_name") for r in hunt_data.get("rules", []))
        if not has_source_ref:
            if (
                not isinstance(global_source_table_name, str)
                or not global_source_table_name.strip()
            ):
                raise ValueError(
                    "Either 'global_source_table_name' or per-rule 'source_table_name' is required."
                )
        # A blank one defers to the per-rule 'source_table_name'. Anything else must name a table.
        if global_source_table_name is not None and str(global_source_table_name).strip():
            HuntValidator._validate_table_name(
                "'global_source_table_name'", global_source_table_name, split=plain_source_name
            )

        if (
            not isinstance(checkpoint_timestamp_field, str)
            or not checkpoint_timestamp_field.strip()
        ):
            raise ValueError(
                "Invalid 'checkpoint_timestamp_field'. It should be a non-empty string."
            )
        # The runner reads 'timestamp_field' first, so a document carrying one is held to the same.
        for field in (checkpoint_timestamp_field, hunt_data.get("timestamp_field")):
            if field:
                plain_column_name(str(field).strip())

        # A string such as "false" would read as enabled, so only a YAML bool is taken.
        enabled = hunt_data.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"Invalid 'enabled' value: {enabled!r}. It should be true or false.")

        HuntValidator._validate_query(hunt_data.get("query"))

    @staticmethod
    def _validate_query(query: Any) -> None:
        """Refuse a direct ``query`` the hunt runner would drop.

        The hunts API never writes one, but a governance action can, and the
        runner sends it to ClickHouse as written.
        """
        if query is None:
            return
        if not isinstance(query, str):
            raise ValueError(f"Invalid 'query'. It should be SQL text, not {query!r}.")
        if not query.strip():
            return
        refusal = refuse_direct_query(query)
        if refusal is not None:
            raise ValueError(f"Invalid 'query': {refusal}")

    @staticmethod
    def _validate_table_name(
        label: str,
        value: Any,
        *,
        split: Callable[[str], tuple[str, str]] = plain_table_name,
    ) -> None:
        """Refuse a source or results table that is not a plain ``table`` or ``database.table``.

        The runner splices the source into ``FROM`` and the target into
        ``INSERT INTO``, so anything else could name a table function that reads
        from, or writes every detection to, another host. ``split`` is
        :func:`plain_source_name` for a source, whose name may carry ``-``.
        """
        if not isinstance(value, str):
            raise ValueError(f"Invalid {label}. It should be a table name, not {value!r}.")
        try:
            split(value)
        except ValueError as exc:
            raise ValueError(f"Invalid {label}: {exc}") from exc

    @staticmethod
    def _validate_customers(hunt_data: dict) -> None:
        """Refuse a hunt whose customers are missing or not a list.

        One with ``org_lists`` may have none, and each of its rules must name one of them.
        """
        customers = hunt_data.get("customers")
        if ORG_LISTS not in hunt_data:
            if not customers or not isinstance(customers, list):
                raise ValueError("Customers list is missing or invalid.")
            return
        lists = hunt_data[ORG_LISTS]
        if not isinstance(lists, dict) or not all(isinstance(o, list) for o in lists.values()):
            raise ValueError(f"Invalid '{ORG_LISTS}'. It should give each name a list of orgs.")
        if hunt_data.get("enabled", True) is False:
            # It runs nothing, so one with a rule at fault can be switched off.
            return
        for entry in rule_entries(hunt_data.get("rules")):
            try:
                orgs_of(hunt_data, entry)
            except ValueError as exc:
                raise ValueError(f"Rule '{entry['rule_name']}' {exc}") from exc

    @staticmethod
    def _validate_rules(
        hunt_data: dict,
        rules_dir: str | Path,
        source_registry: Any = None,
        held_rules: Collection[str] | None = None,
        hunt_id: str = "",
    ) -> None:
        """Validate rules configuration and the rule files the hunt runner reads."""
        rules = hunt_data.get("rules", [])
        if held_rules is not None:
            named = [str(rule_info.get("rule_name") or "") for rule_info in rules]
            missing = [name for name in missing_rules(rules_dir, named) if name not in held_rules]
            if missing:
                raise UnknownRuleError(missing)
        for rule_info in rules:
            rule_name = rule_info.get("rule_name")
            fields = (
                ("source_table_name", plain_source_name),
                ("target_table_name", plain_table_name),
            )
            for field, split in fields:
                table = rule_info.get(field)
                if table is not None:
                    HuntValidator._validate_table_name(
                        f"'{field}' of rule '{rule_name}'", table, split=split
                    )
            rule_path = rule_file(rules_dir, str(rule_name or ""), ".yaml")
            if rule_path.is_file():
                if hunt_data.get("enabled", True) is not False:
                    payload = HuntValidator.validate_rule_file(rule_path)
                    # Only the generated hunt leaves out the orgs such a rule is held for.
                    if not runs_feed_rule(hunt_id, hunt_data, payload):
                        raise GeneratedRuleError(
                            f"Rule '{rule_name}' is written from a rule feed, so only its "
                            "generated hunt may name it: copy it to a rule of your own"
                        )
            else:
                # Rule file may be uploaded AFTER the hunt is drafted (create-then-add).
                # Warn instead of blocking. The file is checked once it exists.
                logger.warning(
                    f"Rule file not found for hunt rule '{rule_name}' at {rule_path}; "
                    "create-time existence check skipped (rule may be added later)."
                )

            # A source's table carries its label, so the override's table names the source it reads.
            source_table = rule_info.get("source_table_name")
            if source_table and source_registry:
                source_name = plain_source_name(source_table)[1]
                try:
                    source_registry.get_source(source_name)
                except Exception:
                    logger.warning(
                        f"Rule '{rule_name}' reads '{source_table}', and no registered source "
                        f"is named '{source_name}'."
                    )

            initial_checkpoint_lookback_minutes = rule_info.get(
                "initial_checkpoint_lookback_minutes"
            )
            if initial_checkpoint_lookback_minutes is None:
                logger.warning(
                    "Missing 'initial_checkpoint_lookback_minutes' value in Hunt Config. Default Value will be used."
                )
            elif (
                not isinstance(initial_checkpoint_lookback_minutes, int)
                or initial_checkpoint_lookback_minutes <= 0
            ):
                raise ValueError(
                    f"Invalid 'initial_checkpoint_lookback_minutes' value: {initial_checkpoint_lookback_minutes}. It should be a positive integer."
                )

    @staticmethod
    def _validate_scheduling_fields(hunt_data: dict) -> None:
        """Validate optional scheduling fields if present."""
        scheduling_mode = hunt_data.get("scheduling_mode")
        if scheduling_mode is not None and scheduling_mode not in ("adaptive", "cron"):
            raise ValueError(
                f"Invalid 'scheduling_mode': '{scheduling_mode}'. Must be 'adaptive' or 'cron'."
            )

        min_interval = hunt_data.get("min_interval_seconds")
        if min_interval is not None:
            if not isinstance(min_interval, (int, float)) or min_interval < 0:
                raise ValueError(f"Invalid 'min_interval_seconds': {min_interval}. Must be >= 0.")

        # The same values the runner reads (spec_loader._resolve_schedule_value).
        schedule = hunt_data.get("schedule")
        if isinstance(schedule, dict):
            entries = [("schedule.interval", schedule.get("interval"))]
            entries.append(("schedule.cron", schedule.get("cron")))
        else:
            cron = hunt_data.get("cron")
            flat = cron if isinstance(cron, list) else [cron]
            entries = [("cron", entry) for entry in flat]
            if isinstance(cron, list) and not all(str(entry or "").strip() for entry in cron):
                raise ValueError("Invalid 'cron': each entry must say how often the hunt runs.")
        for field_name, entry in entries:
            if isinstance(entry, (str, int)) and str(entry).strip():
                try:
                    if parse_interval(entry) <= 0:
                        raise ValueError("the interval must be more than 0 seconds")
                except ValueError as exc:
                    raise ValueError(f"Invalid '{field_name}' {entry!r}: {exc}") from exc

    @staticmethod
    def validate_rule_file(rule_path: Path) -> dict:
        """Check a rule file reads as the YAML mapping the hunt runner compiles.

        :param rule_path: The rule's ``{name}.yaml``.
        :returns: The mapping it holds.
        :raises ValueError: If the file cannot be read as YAML, is not a mapping,
            or names a source that is not a plain table name. The runner drops
            such a rule.
        """
        try:
            payload = yaml_load(rule_path)
        except (YAMLError, UnicodeDecodeError, OSError) as e:
            raise ValueError(f"Rule file {rule_path} cannot be read as YAML: {e}") from e
        if not isinstance(payload, dict):
            raise ValueError(f"Rule file {rule_path} is not a YAML mapping")
        HuntValidator.validate_rule_source(payload, f"rule file {rule_path.name}")
        return payload

    @staticmethod
    def validate_rule_source(payload: dict, label: str) -> None:
        """Check a rule document's ``source_db`` and ``source_table`` name a source table.

        :param payload: The rule document, as the hunt runner reads it.
        :param label: What the message names the rule as, such as ``rule file x.yaml``.
        :raises ValueError: If the pair is not a plain source table name. The runner
            drops such a rule.
        """
        source = rule_source(
            str(payload.get("source_db") or ""), str(payload.get("source_table") or "")
        )
        if source:
            HuntValidator._validate_table_name(
                f"source of {label}", source, split=plain_source_name
            )
