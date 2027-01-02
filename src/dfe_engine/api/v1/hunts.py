#  Project:      dfe-engine
#  File:         src/dfe_engine/api/v1/hunts.py
#  Purpose:      REST API for hunt engine status, listing, and ad-hoc execution
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Hunts router -- scheduling status + hunt config CRUD + per-hunt run state.

Hunts execute in the separate dfe-hunt-runner service (pull-based, coordinated via
ClickHouse), not in this API process. This router provides:
- Scheduling status (runner liveness via active ClickHouse leases)
- Hunt configuration CRUD (YAML under ``hunts.hunt_dir``)
- Paginated hunt list with search, each row carrying its current run state
- One hunt's finished fires: row count, error, duration and cost, without the rows
- On-demand execution: queue a fire the running runner claims on its next poll

Current run state rides the LIST rows. The page renders a table of hunts, so a
per-hunt status endpoint would be one request per row for something one query
already answers for all of them. The history of each fire is the executions list.
"""

import contextlib
import time
from collections.abc import Callable, Collection
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import AliasChoices, BaseModel, Field, field_validator
from scalo.api import (
    DryRun,
    ListParams,
    ListQuery,
    McpHints,
    Page,
    ProblemError,
    decode_page_token,
    encode_page_token,
    filter_by_search,
    list_query,
    paginate,
    scalo_extra,
    sort_by_order,
)
from scalo.logger import logger

from dfe_engine.api.deps import (
    CurrentUser,
    HuntConfigReg,
    OptionalAlertDestRegistry,
    OptionalRuleReg,
    Settings,
    get_clickhouse_client,
    get_interactive_clickhouse_client,
    held_org_names,
    held_tenant_ids,
    reads_every_org,
    refuse_unheld_orgs,
    refuse_unknown_orgs,
    registered_orgs,
    require_action,
    require_platform_action,
    unheld_orgs,
)
from dfe_engine.api.errors import ErrorCode, backend_failure
from dfe_engine.api.review import apply_review_headers, name_taken, review_audit_detail
from dfe_engine.api.v1.alerts import hunt_changed_meanwhile, refuse_other_orgs_hunts
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth.audit import audit_permission_denied, audit_resource_change
from dfe_engine.auth.models import AuthContext
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.gitcrud.routing import WriteOutcome
from dfe_engine.governance.actions import hunt_as_written
from dfe_engine.hunts.alert_hunt_link import (
    add_destination_to_hunt,
    delete_destinations_owned_by_hunt,
    disown_destination,
    remove_destination_from_hunt,
)
from dfe_engine.hunts.customers import (
    CUSTOMER_TENANT_IDS,
    ORG_LISTS,
    hunt_customers,
    orgs_of,
)
from dfe_engine.hunts.deploy_repo import EditedMeanwhileError
from dfe_engine.hunts.hunt_config_registry import (
    HuntConfigNotFoundError,
    HuntExistsError,
    alert_destination_names_from_config,
    default_display_name,
    resolve_display_name,
)
from dfe_engine.hunts.hunt_target_check import DETECTION_TABLE
from dfe_engine.hunts.rule_compiler import RuleTables, detection_clause, rule_tables
from dfe_engine.hunts.rule_creation_service import CostEstimate, service_from_settings
from dfe_engine.hunts.rule_names import (
    GENERATED_HUNT_PREFIX,
    RuleNameError,
    is_generated_hunt,
    missing_rules,
    rule_entries,
    rule_file,
)
from dfe_engine.hunts.rule_registry import RuleNotFoundError
from dfe_engine.hunts.rule_rewriter import RuleRewriter
from dfe_engine.hunts.run_alert import AlertStatus, reasons_alone
from dfe_engine.hunts.run_status import (
    AlertState,
    HuntExecutionRow,
    RunStatus,
    clear_auto_disable,
    live_runner_count,
    read_hunt_executions,
    read_missed_rules,
    read_run_status,
)
from dfe_engine.hunts.schedule import next_due, phase_offset, read_schedule
from dfe_engine.hunts.schedule_mode import ScheduleMode, stored_mode
from dfe_engine.hunts.smoothing import load_flatness
from dfe_engine.hunts.spec_loader import interval_seconds_for
from dfe_engine.hunts.validator import GeneratedRuleError, HuntValidator, UnknownRuleError
from dfe_engine.names import HuntName, InvalidNameError, validate_rule_name
from dfe_engine.orgs.tenant_scope import tenant_ids_by_org
from dfe_engine.settings import DFESettings
from dfe_engine.yaml_utils import STORED_YAML_ERRORS, YAMLError, yaml_load


def _rules_to_yaml(rule_names: list[str]) -> list[dict[str, str]]:
    return [{"rule_name": name} for name in rule_names]


def _rules_keeping_entries(rule_names: list[str], stored: dict[str, Any]) -> list[dict[str, Any]]:
    """*rule_names* as stored rules, each keeping its stored entry and its per-rule overrides.

    The API takes rules by name only, so an edit would otherwise drop a ``source_table_name``
    or ``target_table_name`` a hunt written straight to the deploy repo gives a rule.
    """
    held: dict[str, list[dict[str, Any]]] = {}
    for entry in reversed(rule_entries(stored.get("rules"))):
        held.setdefault(entry["rule_name"], []).append(entry)
    # A hunt may name one rule twice, each entry with a table of its own.
    return [held[name].pop() if held.get(name) else {"rule_name": name} for name in rule_names]


def _held_rules(stored: dict[str, Any]) -> set[str]:
    """The rule names a stored hunt already names."""
    return {entry["rule_name"] for entry in rule_entries(stored.get("rules"))}


def _refuse_new_rule_names(rules: list[str], stored: dict[str, Any]) -> None:
    """Refuse a rule reference no rule can be created under, unless *stored* already holds it.

    A hunt on disk can name a rule file outside the create rule, and it has to stay
    editable. The rule-file contract refuses a name that leaves the directory either way.

    Raises:
        ProblemError: 422 ``validation_error`` naming the first refused reference.
    """
    held = _held_rules(stored)
    for name in rules:
        if name in held:
            continue
        try:
            validate_rule_name(name)
        except InvalidNameError as exc:
            raise ProblemError(422, str(exc), code="validation_error") from exc


# What the engine writes into a generated hunt that a request body can also carry.
_ENGINE_WRITTEN = (
    "log_buffer",
    "global_target_table_name",
    "global_source_table_name",
    "checkpoint_timestamp_field",
    "scheduling_mode",
    "min_interval_seconds",
    "explain_queries",
)


def _generated_hunt_edit(
    name: str, body: HuntWriteRequest, stored: dict[str, Any], settings: Any, rules: Any
) -> dict[str, Any]:
    """*stored* with the cron and enabled of *body*.

    Raises:
        ProblemError: 422 ``generated_hunt`` when *body* changes anything else, or
            ``validation_error`` for a cron the runner can't read.
    """
    changed = [
        field
        for field in _ENGINE_WRITTEN
        if field in body.model_fields_set and getattr(body, field) != stored.get(field)
    ]
    if body.display_name not in (None, resolve_display_name(stored, name)):
        changed.append("display_name")
    if set(hunt_customers({"customers": body.customers})) != set(hunt_customers(stored)):
        changed.append("customers")
    if set(body.rules) != _held_rules(stored):
        changed.append("rules")
    if changed:
        raise ProblemError(
            422,
            f"Hunt '{name}' is written from rule feeds, so only its cron, destinations and "
            f"enabled can change, not {', '.join(changed)}",
            code="generated_hunt",
        )
    config = {**stored, "cron": body.cron}
    if body.enabled is not None:
        config["enabled"] = body.enabled
    _validate_hunt_config(config, settings, rules, _held_rules(stored), hunt_id=name)
    return config


def _store_edit(
    name: str,
    config: dict[str, Any],
    enabled: bool | None,
    *,
    expected: str,
    user: Any,
    registry: Any,
    rules: Any,
    settings: Any,
    response: Response,
) -> HuntDetailResponse:
    """Save an edited hunt over the text it was made from, and answer with it.

    Raises:
        ProblemError: 409 ``conflict`` when the stored hunt changed since it was read.
    """
    try:
        outcome = registry.save(name, config, created_by=user.user_id, expected=expected)
    except EditedMeanwhileError as exc:
        raise hunt_changed_meanwhile(name) from exc
    _clear_auto_disable(settings, name, enabled=enabled, outcome=outcome)
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "hunt", name, "updated", review_audit_detail(outcome))
    return _hunt_detail(name, config, settings, rules)


def _resolve_customers(request: Request, config: dict[str, Any]) -> None:
    """Store each customer's tenant ids beside the names, as the runner reads them.

    Raises:
        ProblemError: 422 ``unknown_org`` when a customer names no registered org.
    """
    customers = hunt_customers(config)
    refuse_unknown_orgs(request, customers)
    config[CUSTOMER_TENANT_IDS] = tenant_ids_by_org(customers, registered_orgs(request))


def _rules_dir(settings: Any, rules: Any) -> Any:
    """The directory the hunt runner reads rule files from: the registry's, else ``hunts.rules_dir``."""
    return rules.directory if rules is not None else settings.hunts.rules_dir


def _unreadable_rule_error(
    missing: list[str], names: list[str], rules: Any, *, has_org_lists: bool
) -> str:
    """The error a hunt carries while *missing* of its rules' *names* have no stored rule.

    Empty where the runner fires the others, as it does in a hunt with ``org_lists`` or
    beside a rule that came from Sigma.
    """
    if not missing or has_org_lists:
        return ""
    if any(getattr(_stored_rule(rules, name), "origin", None) for name in names):
        return ""
    listed = ", ".join(f"'{name}'" for name in missing)
    return f"The runner cannot fire this hunt: no stored rule named {listed}"


def _stored_rule(rules: Any, name: str) -> Any:
    """The stored rule, or None where it is missing or its file can't be read."""
    try:
        return None if rules is None else rules.get(name)
    except (RuleNotFoundError, *STORED_YAML_ERRORS):
        return None


def _validate_hunt_config(
    config: dict[str, Any],
    settings: Any,
    rules: Any,
    held: Collection[str] = (),
    *,
    hunt_id: str = "",
) -> None:
    """Run the deep HuntValidator on an API create/update hunt config (422 on error).

    Pydantic only checks the request SHAPE. This closes the gap where API CRUD skipped
    rule-file + structural (source/customer) validation. Each rule is looked up as the
    ``{name}.yaml`` the rule registry writes and the hunt runner reads: in the registry's
    directory (the deploy repo's ``config/rules`` under gitops), else ``hunts.rules_dir``.
    A rule with no file is refused, except one in *held*. checkpoint_timestamp_field is
    API-optional so it falls back to the setting then a default. source_registry is None
    (source-ref checks only warn), so an unknown source ref is not blocked here.
    """
    checkpoint_field = (
        config.get("checkpoint_timestamp_field")
        or settings.hunts.checkpoint_timestamp_field
        or "timestamp"
    )
    try:
        HuntValidator.validate_hunt_configuration(
            config,
            _rules_dir(settings, rules),
            checkpoint_field,
            source_registry=None,
            held_rules=held,
            hunt_id=hunt_id,
        )
    except UnknownRuleError as exc:
        listed = ", ".join(f"'{name}'" for name in exc.missing)
        raise ProblemError(422, f"Not a stored rule: {listed}", code="unknown_rule") from exc
    except GeneratedRuleError as exc:
        raise ProblemError(422, str(exc), code="generated_rule") from exc
    except ValueError as exc:
        raise ProblemError(422, str(exc), code="validation_error") from exc


def _runnable_rules(
    config: dict[str, Any], settings: Any, directory: Any
) -> list[tuple[str, str, RuleTables]]:
    """Each stored rule the hunt names, with its WHERE and its tables as the runner resolves them.

    A rule with no file yet, one the validator already refused, or one the runner resolves
    to no source or target is left out, since the runner skips it and logs why.
    """
    data_database = settings.clickhouse.effective_data_database
    rewriter = RuleRewriter()
    runnable: list[tuple[str, str, RuleTables]] = []
    for entry in config.get("rules", []):
        name = str(entry["rule_name"])
        try:
            path = rule_file(directory, name, ".yaml")
            payload = yaml_load(path) if path.is_file() else None
        except RuleNameError, YAMLError, UnicodeDecodeError, OSError:
            continue
        if not isinstance(payload, dict):
            continue
        where, rule_db, rule_table = detection_clause(payload, rewriter)
        try:
            tables = rule_tables(
                entry,
                rule_db,
                rule_table,
                hunt_source=str(config.get("global_source_table_name") or ""),
                hunt_target=str(config.get("global_target_table_name") or ""),
                default_target=f"{data_database}.{DETECTION_TABLE}",
                default_database=data_database,
            )
        except ValueError:
            continue
        runnable.append((name, where, tables))
    return runnable


def hunt_targets(
    config: dict[str, Any], settings: Any, rules_dir: Any
) -> dict[tuple[str, str], None]:
    """Each ``(database, table)`` a rule of the hunt writes detections to, once, in rule order.

    An entry naming no rule is left out, since a hunt read from the deploy repo can hold one.

    Args:
        config: The hunt, each of its rules a mapping or a bare rule name.
        settings: The engine settings.
        rules_dir: The directory the runner reads rule files from.
    """
    rules = hunt_as_written(config).get("rules")
    entries = rules if isinstance(rules, list) else []
    named = [entry for entry in entries if isinstance(entry, dict) and "rule_name" in entry]
    runnable = _runnable_rules({**config, "rules": named}, settings, rules_dir)
    return dict.fromkeys((tables.target_db, tables.target_table) for _, _, tables in runnable)


def _check_hunt_will_run(
    config: dict[str, Any], settings: Any, rules: Any, tenant_ids: list[str] | None
) -> None:
    """Refuse a hunt the runner could not run.

    Each results table a rule writes to is held to the columns the runner's INSERT names,
    and each stored rule passes the query check a save runs against the table the runner
    reads for it. The results tables are then given their row policy. Nothing is checked against ClickHouse where none
    is configured or reachable.
    ``tenant_ids`` are the orgs the author may read, or None for every org.

    Raises:
        ProblemError: 422 ``invalid_target`` for a table the INSERT does not fit, and 422
            ``invalid_sql`` for a rule ClickHouse cannot run.
    """
    service = service_from_settings(settings)
    rules_dir = _rules_dir(settings, rules)
    targets = hunt_targets(config, settings, rules_dir)
    refusal = service.targets_error(targets)
    if refusal:
        raise ProblemError(422, f"Hunt not saved: {refusal}", code=ErrorCode.INVALID_TARGET)
    problems: list[dict[str, Any]] = []
    for name, where, tables in _runnable_rules(config, settings, rules_dir):
        for error in service.check_stored(
            tables.source_db, tables.source_table, where, tenant_ids=tenant_ids
        ):
            entry_error = error.model_dump(exclude_none=True)
            entry_error["message"] = f"rule '{name}': {error.message}"
            problems.append(entry_error)
    if problems:
        raise ProblemError(
            422,
            "Hunt not saved: " + "; ".join(p["message"] for p in problems),
            code=ErrorCode.INVALID_SQL,
            sql_errors=problems,
        )
    service.fence_targets(targets)


router = APIRouter(prefix="/hunts", tags=["hunts"], dependencies=[WRITE_TURN])


# -- Response models -----------------------------------------


class HuntEngineStatus(BaseModel):
    """Current state of the background hunt scheduler."""

    running: bool = Field(description="Whether at least one hunt runner is alive")
    runners: int = Field(
        default=0, description="Hunt runners that beat within their last two polls"
    )
    hunt_count: int = Field(default=0, description="Number of loaded hunts across all schedulers")
    scheduling_mode: str = Field(default="", description="Scheduling mode (cron, adaptive)")


class HuntSummary(BaseModel):
    """Summary of a configured hunt, with what the runner has done with it."""

    name: str = Field(description="Hunt file name (YAML stem, unique)")
    display_name: str = Field(description="Human-readable hunt label")
    customer: str = Field(default="", description="First customer in config (legacy summary field)")
    customers: list[str] = Field(default_factory=list)
    cron: str | list[str] = Field(default="", description="Cron schedule expression(s)")
    rules: list[str] = Field(default_factory=list)
    source_table: str = Field(default="")
    target_table: str = Field(default="")
    last_run: int | None = Field(
        default=None,
        description="Epoch seconds of the last window that committed; null = never run",
    )
    running: bool = Field(
        default=False, description="A runner holds a live lease on this hunt right now"
    )
    last_run_rows: int | None = Field(
        default=None,
        description="Rows the last completed run wrote; null = no run recorded",
    )
    too_aggressive: bool = Field(
        default=False,
        description="The hunt's schedule is tighter than it can keep up with",
    )
    run_requested: bool = Field(
        default=False, description="An ad-hoc run is queued and not yet claimed"
    )
    next_due: int | None = Field(
        default=None,
        description="Epoch seconds of the next scheduled fire; null = no rate schedule",
    )
    enabled: bool = Field(
        default=True,
        description=(
            "Whether the runner fires this hunt. False keeps its YAML, state and watermark "
            "and fires nothing."
        ),
    )
    auto_disabled_at: int | None = Field(
        default=None,
        description=(
            "When the runner stopped the hunt after repeated resource-limit failures, epoch seconds"
        ),
    )
    auto_disabled_reason: str = Field(
        default="",
        description="The ClickHouse error category and code that tripped the auto-disable",
    )
    missing_rules: list[str] = Field(
        default_factory=list,
        description="Rules the hunt names that no stored rule file backs",
    )
    error: str = Field(
        default="",
        description="Why the runner cannot fire the hunt, or why its newest fire failed. Empty otherwise",
    )


# Who the rule is for, shown only on request, then what the rule's own file says.
_NOT_SHOWN_FROM_ENTRY = frozenset(
    {"orgs", "held", "over", "display_name", "severity", "description"}
)


class HuntRuleEntry(BaseModel):
    """One rule a hunt runs, as the hunt YAML names it.

    ``display_name``, ``severity`` and ``description`` are read from the stored rule
    when the detail is built. They are not written back onto the hunt.
    """

    rule_name: str
    display_name: str | None = Field(
        default=None,
        description="The stored rule's title. Absent when the rule file is missing or unreadable",
    )
    severity: str | None = Field(
        default=None,
        description="The stored rule's severity. Absent when the rule file is missing or unreadable",
    )
    description: str | None = Field(
        default=None,
        description=(
            "What the stored rule detects. Absent when the rule file is missing "
            "or the rule has no description"
        ),
    )
    target_table_name: str | None = None
    source: str | None = Field(
        default=None,
        validation_alias=AliasChoices("source_table_name", "source"),
        description=(
            "The table the rule reads in place of the hunt's, stored as source_table_name, "
            "the key the runner reads"
        ),
    )
    initial_checkpoint_lookback_minutes: int | None = None
    orgs: str | None = Field(
        default=None,
        description=(
            "Which of the hunt's org_lists the rule is for, absent in a hunt with none. "
            "This, held, over and fault are read back by GET alone"
        ),
    )
    held: dict[str, Any] = Field(
        default_factory=dict,
        description="Each org of those the rule doesn't run for, with why",
    )
    over: dict[str, int] = Field(  # noqa: V107
        default_factory=dict,
        description="Each org the rule runs for above its limit, with the count that is over",
    )
    fault: str = Field(
        default="", description="Why the runner can't tell which orgs the rule is for, else empty"
    )


_CUSTOMERS = (
    "Names of the registered orgs the hunt reads. The engine resolves each to its tenant ids "
    "when it saves the hunt, and the runner reads no other org's rows. Empty only for a hunt "
    "written from rule feeds that runs no rule now."
)
_RULES = (
    "Rule names, each the ``{name}.yaml`` rule file the hunt runner reads. Empty only for a "
    "hunt written from rule feeds that runs no rule now."
)


class _HuntConfigFields(BaseModel):
    """Shared hunt config fields (write and detail differ on ``rules``)."""

    display_name: str | None = Field(
        default=None,
        description="Human-readable label (defaults from ``name`` when omitted on write)",
    )
    cron: str | Annotated[list[str], Field(min_length=1)] = Field(
        description="Cron expression or list of expressions"
    )
    log_buffer: int = Field(default=60, ge=1)
    global_target_table_name: str | None = Field(
        default=None,
        description="Results table override; the rule's query carries its own target when omitted",
    )
    global_source_table_name: str | None = None
    customers: list[str] = Field(description=_CUSTOMERS)
    checkpoint_timestamp_field: str | None = None
    scheduling_mode: str | None = None
    min_interval_seconds: int | None = None
    explain_queries: bool | None = None


class HuntWriteRequest(_HuntConfigFields):
    """Hunt scheduler payload for create/update (without hunt file ``name``)."""

    # The read model carries its own enabled flag: here None keeps the stored flag on
    # an update, so an edit of the cron never re-enables a hunt an operator stopped.
    enabled: bool | None = Field(
        default=None,
        description=(
            "Whether the runner fires this hunt. Omitted on an update keeps the stored "
            "value. True also clears a stop the runner put on the hunt."
        ),
    )
    rules: list[str] = Field(description=_RULES)

    @field_validator("rules", mode="before")
    @classmethod
    def _rules_must_be_names(cls, v: Any) -> Any:
        if not isinstance(v, list):
            return v
        for item in v:
            if isinstance(item, dict):
                raise ValueError(
                    "rules must be a list of rule name strings, not rule objects "
                    "(edit hunt YAML directly for per-rule overrides)"
                )
        return v

    @field_validator("rules")
    @classmethod
    def _rules_non_empty_names(cls, v: list[str]) -> list[str]:
        cleaned = [name.strip() for name in v]
        if any(not name for name in cleaned):
            raise ValueError("rule names must be non-empty strings")
        return cleaned

    def to_config_dict(self, *, hunt_name: str) -> dict[str, Any]:
        """The stored hunt config this request writes for *hunt_name*."""
        display = (
            self.display_name if self.display_name is not None else default_display_name(hunt_name)
        )
        data = self.model_dump(exclude_none=True, exclude={"display_name"})
        data["display_name"] = display
        data["rules"] = _rules_to_yaml(self.rules)
        return data


class MissedRule(BaseModel):
    """A rule that didn't read the window of its hunt's last completed fire for every org."""

    rule_name: str = Field(description="The rule's file name")
    reason: str = Field(description="The window it missed, and why")


class HuntDetailResponse(_HuntConfigFields):
    """Full hunt configuration returned from GET/create/update."""

    name: str = Field(description="Hunt file name (YAML stem)")
    display_name: str = Field(description="Resolved human-readable label")  # ty: ignore[incompatible-mutable-override]  # the response model narrows the field, never writes it
    enabled: bool = Field(
        default=True,
        description=(
            "Whether the runner fires this hunt. False keeps its YAML, state and watermark "
            "and fires nothing."
        ),
    )
    # Empty for a YAML hunt that runs a direct query, which the API never writes.
    rules: list[HuntRuleEntry] = Field(default_factory=list)
    query: str | None = Field(
        default=None,
        description="The SQL a YAML hunt runs in place of rules, read from the deploy repo",
    )
    # A stored hunt naming none is shown, and runs nothing.
    customers: list[str] = Field(
        default_factory=list, description="Names of the registered orgs the hunt reads"
    )
    customer_tenant_ids: dict[str, list[str]] = Field(  # noqa: V107
        default_factory=dict,
        description=(
            "Each customer's tenant ids, resolved when the hunt was saved: the _org_id "
            "values the runner reads. A customer missing here stops every run, or with "
            "org_lists is a miss for each rule listing it."
        ),
    )
    org_lists: dict[str, list[str]] = Field(  # noqa: V107
        default_factory=dict,
        description=(
            "Lists of orgs the rules of a generated hunt name, empty for any other. Read "
            "back by GET alone"
        ),
    )
    # The runner's stop rides on GET alone: a save answers with what it stored, and a
    # save naming enabled true has just cleared the stop.
    auto_disabled_at: int | None = Field(
        default=None,
        description="When the runner stopped the hunt after repeated resource-limit failures, epoch seconds",
    )
    auto_disabled_reason: str = Field(
        default="", description="The ClickHouse error category and code that tripped the stop"
    )
    missing_rules: list[str] = Field(
        default_factory=list,
        description="Rules the hunt names that no stored rule file backs",
    )
    # Read back by GET alone, like the stop.
    missed_rules: list[MissedRule] | None = Field(
        default=None,
        description=(
            "Rules that missed the last completed fire, which ran the others. Null when "
            "ClickHouse didn't say, and in the answer to a write"
        ),
    )
    error: str = Field(
        default="",
        description="Why the runner cannot fire the hunt, or why its newest fire failed. Empty otherwise",
    )

    @classmethod
    def from_stored_config(
        cls, name: str, config: dict[str, Any], *, orgs: bool = False
    ) -> HuntDetailResponse:
        """Build the response from a stored hunt config, with who each rule is for if *orgs*."""
        payload = {k: v for k, v in config.items() if k not in ("hunt_id", "name", ORG_LISTS)}
        payload["rules"] = [
            {k: v for k, v in entry.items() if k not in _NOT_SHOWN_FROM_ENTRY}
            | (_who_for(config, entry) if orgs else {})
            for entry in rule_entries(config.get("rules"))
        ]
        lists = config.get(ORG_LISTS)
        if orgs and isinstance(lists, dict):
            payload[ORG_LISTS] = {
                str(of): [org for org in held if isinstance(org, str)]
                for of, held in lists.items()
                if isinstance(held, list)
            }
        payload["display_name"] = resolve_display_name(config, name)
        stored_ids = config.get(CUSTOMER_TENANT_IDS)
        # A hand-written entry the runner would not read is shown as absent, not a 500.
        payload[CUSTOMER_TENANT_IDS] = (
            {
                customer: [i for i in ids if isinstance(i, str)]
                for customer, ids in stored_ids.items()
                if isinstance(customer, str) and isinstance(ids, list)
            }
            if isinstance(stored_ids, dict)
            else {}
        )
        return cls.model_validate({"name": name, **payload})


def _who_for(config: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """What *entry* says of the orgs its rule is for, and why the runner can't read it if so."""
    name, held, over = (entry.get(key) for key in ("orgs", "held", "over"))
    try:
        orgs_of(config, entry)
        fault = ""
    except ValueError as exc:
        fault = f"The rule {exc}"
    return {
        "orgs": name if isinstance(name, str) else None,
        "held": {str(org): why for org, why in held.items()} if isinstance(held, dict) else {},
        "over": {str(org): count for org, count in over.items() if isinstance(count, int)}
        if isinstance(over, dict)
        else {},
        "fault": fault,
    }


class HuntCreateRequest(HuntWriteRequest):
    """Body for creating a hunt under a new name."""

    name: HuntName = Field(description="Hunt file name (YAML stem); must be unique")
    customers: list[str] = Field(min_length=1, description=_CUSTOMERS)
    rules: list[str] = Field(min_length=1, description=_RULES)

    @field_validator("rules")
    @classmethod
    def _rules_can_be_created(cls, v: list[str]) -> list[str]:
        for name in v:
            validate_rule_name(name)
        return v


class ExecutionAlert(BaseModel):
    """What became of the alert a fire owed."""

    state: AlertStatus = Field(
        description=(
            "waiting to be tried again, sent to every destination, or failed: at least one "
            "destination was given up on"
        )
    )
    tries: int = Field(description="How many times it was tried")
    error: str | None = Field(
        default=None,
        description=(
            "Why a destination last missed it, in fixed words, each after the destination's "
            "name where the caller may see it (alert:read). Null when there is none"
        ),
    )
    waiting_for: list[str] = Field(
        description=(
            "The destinations that haven't taken it yet. Empty once it is sent or failed, "
            "and for a caller without alert:read"
        )
    )
    next_try_time: int | None = Field(
        default=None,
        description="Epoch seconds when it is next tried. Null unless it is waiting",
    )


class HuntExecution(BaseModel):
    """One finished fire of a hunt, as it went for a rule where one is asked about.

    The rows it wrote are not included.
    """

    execution_id: str = Field(
        description="This fire's id: the hunt name and the scheduled fire, as {hunt}:{fire}"
    )
    fire: int = Field(description="Epoch seconds of the scheduled fire")
    status: str = Field(
        description="completed, or failed when the fire raised or the rule missed it"
    )
    rows_returned: int = Field(
        description="Rows the fire wrote, for all its rules. 0 where it or the rule failed"
    )
    error: str | None = Field(
        default=None,
        description=(
            "Why the fire failed, the window the rule missed for some org and why, or which "
            "rules a completed fire ran without. Absent otherwise"
        ),
    )
    execution_time_ms: float = Field(description="How long the fire took, in milliseconds")
    cost_window_minutes: int = Field(
        description="Lookback the alert-volume estimate counted over, 0 when it was not measured"
    )
    cost_estimate: CostEstimate
    alert: ExecutionAlert | None = Field(
        default=None,
        description=(
            "The alert of the whole hunt fire, or null where it owed none. One message covers "
            "every rule of the hunt that matched, so a rule's list can show an alert for a "
            "fire in which that rule matched nothing"
        ),
    )


class HuntRunQueued(BaseModel):
    """Response from queueing an ad-hoc hunt run."""

    hunt_name: str = Field(description="Hunt file name the run was queued for")
    queued: bool = Field(default=True, description="The run is recorded and waiting to be claimed")
    requested_fire: int = Field(description="Epoch seconds the run was queued at")
    poll_seconds: float = Field(
        description="How often a runner looks for work, so the longest wait before it starts"
    )


# -- Dependencies --------------------------------------------


def _data_database_client(settings: DFESettings) -> tuple[Any, str]:
    """The ClickHouse client and data database the coordination tables live in."""
    return get_clickhouse_client(settings), settings.clickhouse.effective_data_database


def _clickhouse_unreachable(exc: BaseException) -> bool:
    """True only when *exc* means ClickHouse could not be reached.

    A CONNECTION outage, or scalo's ServiceUnavailable once the reconnect budget is
    spent. Everything else -- a query error, a missing table, a bug in this process
    -- is NOT a reachability problem and must not be reported as one.
    """
    from scalo.resilience import ServiceUnavailable

    from dfe_engine.clickhouse.errors import is_connection_error

    return isinstance(exc, ServiceUnavailable) or is_connection_error(exc)


def _live_runners(settings: DFESettings) -> int:
    """Best-effort count of hunt runners that have beaten within their last two polls.

    Hunt execution runs in the separate dfe-hunt-runner service and coordinates via
    ClickHouse. Each runner writes a row to hunt_runner_heartbeat at the top of every
    tick. Returns 0 (never errors) when ClickHouse is unreachable or the coordination
    table does not exist yet.
    """
    try:
        client, db = _data_database_client(settings)
        return live_runner_count(client, db, int(time.time()))
    except Exception:
        return 0


def _run_status_for(settings: DFESettings, hunt_names: list[str], now: int) -> dict[str, RunStatus]:
    """Per-hunt run state, or an empty map when ClickHouse cannot answer.

    Best-effort on purpose: the hunt list is configuration, and it has to keep
    rendering when the data plane is down. A row then shows no run state rather
    than the whole page failing.
    """
    try:
        client, db = _data_database_client(settings)
        return read_run_status(client, db, hunt_names, now)
    except Exception as exc:
        logger.warning("hunt run status unavailable", error=str(exc))
        return {}


def _missed_rules_of(settings: DFESettings, name: str) -> list[MissedRule] | None:
    """The rules the hunt's last completed fire ran without, or None if ClickHouse didn't say."""
    try:
        client, db = _data_database_client(settings)
        missed = read_missed_rules(client, db, name)
    except Exception as exc:
        logger.warning("hunt missed rules unavailable", hunt=name, error=str(exc))
        return None
    return [MissedRule(rule_name=rule, reason=reason) for rule, reason in missed.items()]


def _clear_auto_disable(
    settings: DFESettings, name: str, *, enabled: bool | None, outcome: WriteOutcome | None
) -> None:
    """Lift the runner's stop on a hunt when a direct save names ``enabled: true``.

    The clear is written whatever the table holds, since the runner may have a stop
    it has not yet recorded. An edit that omits ``enabled`` leaves the stop where it is, and so does a save
    routed to a review branch, since nothing has changed on the branch the runner
    reads. The YAML is saved by now, so a failure is told to the caller as 503
    rather than answering 200 over a hunt that is still stopped.

    Raises:
        ProblemError: 503 ``auto_disable_not_cleared`` when ClickHouse did not take it.
    """
    if enabled is not True or (outcome is not None and outcome.review_required):
        return
    try:
        client, db = _data_database_client(settings)
        clear_auto_disable(client, db, name)
    except Exception as exc:
        raise backend_failure(
            503,
            "auto_disable_not_cleared",
            f"Hunt '{name}' was saved, but the runner's stop on it could not be cleared. "
            "Repeat the request once ClickHouse answers.",
            exc,
            event="hunt auto-disable not cleared",
            hunt=name,
        ) from exc


def _enabled_flag(value: Any) -> bool:
    """A stored ``enabled`` as the flag the runner reads: absent is on, anything but True is off."""
    return value is None or value is True


def current_schedule_mode(request: Request) -> ScheduleMode:
    """How hunts are scheduled now, as committed to the deploy repo."""
    return stored_mode(getattr(request.app.state, "gitcrud", None)).mode


def _learned_offsets(settings: DFESettings, mode: ScheduleMode) -> dict[str, tuple[int, int]]:
    """The offsets ``hunt_schedule`` holds, read once per listing while the leveller is on.

    Best-effort like the run state: an unreadable table leaves every next_due on
    its hash offset rather than failing the page.
    """
    if mode is not ScheduleMode.AUTO_LEVEL:
        return {}
    try:
        client, db = _data_database_client(settings)
        return read_schedule(client, db)
    except Exception as exc:
        logger.warning("hunt schedule offsets unavailable", error=str(exc))
        return {}


def schedule_flatness(settings: DFESettings, mode: ScheduleMode) -> tuple[float | None, int]:
    """How flat the load is with the hunts fired as *mode* fires them, and the hunts costed.

    Best-effort: (None, 0) where ClickHouse cannot answer.
    """
    fraction = settings.hunts.phase_spread_fraction
    try:
        client = get_interactive_clickhouse_client(settings)
        db = settings.clickhouse.effective_data_database
        published = read_schedule(client, db)
        if mode is not ScheduleMode.AUTO_LEVEL:
            published = {
                hunt_id: (interval, phase_offset(hunt_id, interval, fraction))
                for hunt_id, (interval, _) in published.items()
                if interval > 0
            }
        return load_flatness(
            client, db, published, settings=settings.hunts.smoothing, fraction=fraction
        )
    except Exception as exc:
        logger.warning("hunt load flatness unavailable", error=str(exc))
        return None, 0


def _next_due(
    row: dict[str, Any], now: int, fraction: float, learned: dict[str, tuple[int, int]]
) -> int | None:
    """The hunt's next fire, from the same cron reading and offset source the runner uses.

    A learned offset applies only while the hunt's interval matches the one it was
    learned for, as in the runner.
    """
    try:
        interval = interval_seconds_for({"cron": row.get("cron")}, row["name"])
    except AttributeError, TypeError, ValueError:  # a list that is empty or holds a bad cron
        interval = None
    if interval is None:
        return None
    offset = None
    if row["name"] in learned and learned[row["name"]][0] == interval:
        offset = learned[row["name"]][1]
    return next_due(row["name"], interval, now, fraction, offset)


def _hunt_row_to_summary(
    row: dict[str, Any],
    status: RunStatus | None,
    now: int,
    fraction: float,
    learned: dict[str, tuple[int, int]],
    rules_dir: Any,
    rules: Any,
) -> HuntSummary:
    customers = row.get("customers") or []
    cron = row.get("cron") or ""
    names = row.get("rules") or []
    missing = missing_rules(rules_dir, names)
    # No status = the runner has never touched this hunt, or ClickHouse is down.
    run = status or RunStatus(hunt_id=row["name"])
    return HuntSummary(
        name=row["name"],
        display_name=row["display_name"],
        customer=customers[0] if customers else "",
        customers=customers,
        cron=[str(entry) for entry in cron] if isinstance(cron, list) else str(cron),
        rules=row.get("rules", []),
        source_table=row.get("source_table", ""),
        target_table=row.get("target_table", ""),
        last_run=run.last_run,
        running=run.running,
        last_run_rows=run.last_run_rows,
        too_aggressive=run.too_aggressive,
        run_requested=run.run_requested,
        next_due=_next_due(row, now, fraction, learned),
        enabled=_enabled_flag(row.get("enabled")),
        auto_disabled_at=run.auto_disabled_at,
        auto_disabled_reason=run.auto_disabled_reason,
        missing_rules=missing,
        error=row.get("error")
        or _unreadable_rule_error(
            missing, names, rules, has_org_lists=bool(row.get("has_org_lists"))
        )
        or run.error,
    )


def _hunt_detail(
    name: str, config: dict[str, Any], settings: Any, rules: Any, *, orgs: bool = False
) -> HuntDetailResponse:
    """The stored hunt with what its rule files say, and who each rule is for if *orgs*.

    A missing or unreadable rule file leaves its title, severity and description blank.
    """
    detail = HuntDetailResponse.from_stored_config(name, config, orgs=orgs)
    names = [entry.rule_name for entry in detail.rules]
    detail.missing_rules = missing_rules(_rules_dir(settings, rules), names)
    detail.error = _unreadable_rule_error(
        detail.missing_rules, names, rules, has_org_lists=ORG_LISTS in config
    )
    for entry in detail.rules:
        # The registry still holds a rule whose file went since it was read.
        if entry.rule_name in detail.missing_rules:
            continue
        if stored := _stored_rule(rules, entry.rule_name):
            entry.display_name = stored.name
            entry.severity = stored.severity
            entry.description = stored.description
    return detail


# -- Endpoints -----------------------------------------------


@router.get(
    "/status",
    response_model=HuntEngineStatus,
    dependencies=[Depends(require_action(scopes_dict["hunt_read"]))],
)
def get_engine_status(
    user: CurrentUser,
    registry: HuntConfigReg,
    settings: Settings,
) -> HuntEngineStatus:
    """Report hunt scheduling status.

    Hunts execute in the separate dfe-hunt-runner service (pull-based, coordinated
    via ClickHouse), not in this API process, so ``runners`` counts the runners that
    beat within their last two polls and ``running`` is whether any did. For "is this
    hunt running", read the per-hunt ``running`` on the hunts list. ``hunt_count`` is
    the configured-hunt count.
    """
    runners = _live_runners(settings)
    return HuntEngineStatus(
        running=runners > 0,
        runners=runners,
        hunt_count=len(registry.list_hunts()),
        scheduling_mode="pull",
    )


_SEARCH_FIELDS = ("name", "display_name", "customers", "rules", "source_table", "target_table")


HuntsList = Annotated[
    ListQuery,
    Depends(
        list_query(
            order_by=("name", "display_name", "source_table", "target_table"),
            tiebreak="name",
            search=_SEARCH_FIELDS,
        )
    ),
]


@router.get(
    "",
    openapi_extra=scalo_extra(mcp=McpHints()),
    response_model=Page[HuntSummary],
    dependencies=[Depends(require_platform_action(scopes_dict["hunt_read"]))],
)
def list_hunts(
    registry: HuntConfigReg,
    rules: OptionalRuleReg,
    user: CurrentUser,
    settings: Settings,
    query: HuntsList,
    request: Request,
    rule: str | None = Query(
        None,
        description="Only the hunts whose rules include this rule, by its exact name",
    ),
) -> Page[HuntSummary]:
    """List the hunts: the scheduled detections, each with its rules and how it last ran.

    Each says when it last ran and is next due, whether it's running now, how many
    rows its last run wrote, and the ``error`` if its newest run failed. A hunt naming
    a rule with no stored rule file carries ``missing_rules``, and an ``error`` where it
    can't run without the rule. One whose file doesn't read is listed by its name,
    with an ``error``.
    """
    raw = registry.list_hunts()
    if rule is not None:
        raw = [row for row in raw if rule in (row.get("rules") or [])]
    raw = filter_by_search(raw, query)
    raw = sort_by_order(raw, query.order_by)
    now = int(time.time())
    status = _run_status_for(settings, [row["name"] for row in raw], now)
    fraction = settings.hunts.phase_spread_fraction
    learned = _learned_offsets(settings, current_schedule_mode(request))
    rules_dir = _rules_dir(settings, rules)
    summaries = [
        _hunt_row_to_summary(row, status.get(row["name"]), now, fraction, learned, rules_dir, rules)
        for row in raw
    ]
    return paginate(summaries, query, bound={"rule": rule})


@router.post(
    "",
    response_model=HuntDetailResponse,
    status_code=201,
    dependencies=[Depends(require_action(scopes_dict["hunt_write"]))],
)
def create_hunt(
    body: HuntCreateRequest,
    user: CurrentUser,
    registry: HuntConfigReg,
    rules: OptionalRuleReg,
    settings: Settings,
    request: Request,
    response: Response,
) -> HuntDetailResponse:
    """Create a new hunt configuration YAML.

    Each rule the hunt names passes the query check a rule save runs, and the results
    table is checked against the columns the runner writes (422 ``invalid_sql``,
    ``invalid_target``).

    A production+team write is routed to a review branch instead of the branch the
    runner git-syncs, and the ``X-DFE-Review-Required`` header says so. 422
    ``unknown_org`` when a customer names no registered org, and 403
    ``org_not_granted`` when it names one the caller may not read. 422 ``generated_hunt``
    for a name that starts with ``feeds_``, which the engine keeps for its own hunts.
    """
    if body.name.startswith(GENERATED_HUNT_PREFIX):
        raise ProblemError(
            422,
            f"A hunt's name can't start with '{GENERATED_HUNT_PREFIX}', which names the hunts "
            "written from rule feeds",
            code="generated_hunt",
        )
    if registry.name_exists(body.name):
        raise name_taken("Hunt", body.name, None)
    config = body.to_config_dict(hunt_name=body.name)
    refuse_unheld_orgs(request, user, scopes_dict["hunt_write"], hunt_customers(config))
    _validate_hunt_config(config, settings, rules)
    _check_hunt_will_run(
        config, settings, rules, held_tenant_ids(request, user, scopes_dict["hunt_write"])
    )
    _resolve_customers(request, config)
    try:
        outcome = registry.save(body.name, config, created_by=user.user_id, create_only=True)
    except HuntExistsError as exc:
        raise name_taken("Hunt", body.name, exc.branch) from None
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "hunt", body.name, "created", review_audit_detail(outcome))
    # A deleted hunt leaves its stop under the name. A clear that fails is logged.
    with contextlib.suppress(ProblemError):
        enabled = _enabled_flag(config.get("enabled"))
        _clear_auto_disable(settings, body.name, enabled=enabled, outcome=outcome)
    return _hunt_detail(body.name, config, settings, rules)


def _execution_cost(row: HuntExecutionRow) -> CostEstimate:
    """The stored estimate, or an unmeasured one when the fire did not record one."""
    if row.cost_estimate:
        try:
            return CostEstimate.model_validate_json(row.cost_estimate)
        except ValueError as exc:
            logger.warning(
                "stored hunt cost estimate does not parse", fire=row.fire, error=str(exc)
            )
    return CostEstimate(
        window_minutes=row.cost_window_minutes,
        warnings=["The alert volume was not measured for this execution."],
    )


def _shown_alert(alert: AlertState | None, *, named: bool) -> ExecutionAlert | None:
    """The stored alert as a caller sees it, with destination names only if *named*."""
    if alert is None:
        return None
    error = alert.error if named else reasons_alone(alert.error)
    return ExecutionAlert(
        state=alert.state,
        tries=alert.tries,
        error=error or None,
        waiting_for=list(alert.waiting_for) if named else [],
        next_try_time=alert.next_try_time,
    )


def executions_page[T: HuntExecution](
    shown: type[T],
    query: Any,
    read: Callable[..., tuple[list[HuntExecutionRow], int]],
    *,
    request: Request,
    user: AuthContext,
) -> Page[T]:
    """One page of the finished fires *read* returns, each as *shown*.

    Raises:
        ProblemError: 503 where ClickHouse can't be reached, 500 for any other failure.
    """
    # The check the destination list makes of a caller who asks for a hunt's destinations.
    named = not request.app.state.settings.auth.enabled or reads_every_org(
        request, user, scopes_dict["alert_read"]
    )
    start = decode_page_token(query) + query.skip
    end = start + query.page_size
    try:
        rows, total = read(limit=query.page_size, offset=start)
    except Exception as exc:
        if not _clickhouse_unreachable(exc):
            logger.exception("could not list executions", error=str(exc))
            raise ProblemError(
                500,
                "The executions could not be listed and the cause was not a ClickHouse "
                "connection failure; the error is in the engine log",
                code="executions_unavailable",
            ) from exc
        logger.error("could not list executions", error=str(exc))
        raise ProblemError(
            503,
            "The hunt coordination tables in ClickHouse are unreachable, so the "
            "executions could not be listed.",
            code="clickhouse_unreachable",
        ) from exc
    items = [
        shown.model_validate(
            asdict(row)
            | {
                "execution_id": f"{row.hunt_id}:{row.fire}",
                "hunt_name": row.hunt_id,
                "error": row.error or None,
                "cost_estimate": _execution_cost(row),
                "alert": _shown_alert(row.alert, named=named),
            }
        )
        for row in rows
    ]
    next_token = encode_page_token(end, query) if end < total else None
    return Page[shown](items=items, next_page_token=next_token, total_size=total)  # ty: ignore[invalid-type-form]  # the model is the caller's


@router.get(
    "/{name}/executions",
    openapi_extra=scalo_extra(mcp=McpHints()),
    response_model=Page[HuntExecution],
    dependencies=[Depends(require_platform_action(scopes_dict["hunt_read"]))],
)
def list_hunt_executions(
    name: str,
    registry: HuntConfigReg,
    query: ListParams,
    settings: Settings,
    user: CurrentUser,
    request: Request,
) -> Page[HuntExecution]:
    """List one hunt's finished runs, newest first, with how much each detected.

    Each item is one run: how many detection rows it wrote, its alert, the error if
    it failed, how long it took and an estimate of its alert volume. The rows
    themselves are in the hunt's ``target_table``. A run that's still queued and a
    one-off rule run aren't listed.

    503 means ClickHouse can't be reached.
    """
    try:
        registry.get(name)
    except HuntConfigNotFoundError:
        raise ProblemError(404, f"Hunt '{name}' not found", code="not_found") from None

    return executions_page(
        HuntExecution,
        query,
        lambda **page: read_hunt_executions(*_data_database_client(settings), name, **page),
        request=request,
        user=user,
    )


@router.get(
    "/{name}",
    openapi_extra=scalo_extra(mcp=McpHints()),
    response_model=HuntDetailResponse,
    dependencies=[Depends(require_platform_action(scopes_dict["hunt_read"]))],
)
def get_hunt(
    name: str,
    user: CurrentUser,
    registry: HuntConfigReg,
    rules: OptionalRuleReg,
    settings: Settings,
) -> HuntDetailResponse:
    """Get one hunt: its schedule, source and target tables, customers and rules.

    Each rule carries its title, severity and description, which are blank for a rule
    with no stored rule file. ``missing_rules`` names those rules, and ``missed_rules``
    those the last completed run went without. ``error`` says why the hunt can't run or
    why its newest run failed, and ``auto_disabled_reason`` why it was stopped.
    """
    try:
        config = registry.get(name)
    except HuntConfigNotFoundError:
        raise ProblemError(404, f"Hunt '{name}' not found", code="not_found") from None
    detail = _hunt_detail(name, config, settings, rules, orgs=True)
    run = _run_status_for(settings, [name], int(time.time())).get(name)
    if run is not None:
        detail.auto_disabled_at = run.auto_disabled_at
        detail.auto_disabled_reason = run.auto_disabled_reason
        detail.error = detail.error or run.error
    detail.missed_rules = _missed_rules_of(settings, name)
    return detail


@router.put(
    "/{name}",
    response_model=HuntDetailResponse,
    dependencies=[Depends(require_action(scopes_dict["hunt_write"]))],
)
def update_hunt(
    name: str,
    body: HuntWriteRequest,
    user: CurrentUser,
    registry: HuntConfigReg,
    rules: OptionalRuleReg,
    settings: Settings,
    request: Request,
    response: Response,
) -> HuntDetailResponse:
    """Replace an existing hunt configuration, resolving its customers afresh.

    A rule that stays in the hunt keeps its stored entry, per-rule source and target
    included. A rule the edit adds is stored by name. The rule and results-table checks
    of the create apply to the kept entries, except that ClickHouse is not asked to plan
    a hunt the update leaves disabled.

    A production+team write is routed to a review branch instead of the branch the
    runner git-syncs, and the ``X-DFE-Review-Required`` header says so. 422
    ``unknown_org`` when a customer names no registered org, 422 ``unknown_rule`` when a
    rule newly named has no stored rule file. 422 ``generated_hunt`` when the hunt is
    written from rule feeds and the edit changes more than its cron or enabled.
    403 ``org_not_granted`` when the hunt reads, or the edit names, an org the caller may
    not change. 409 ``conflict`` when the hunt changed while the edit was being written.
    """
    text, stored = _held_hunt(request, user, registry, name, scopes_dict["hunt_write"])

    if is_generated_hunt(name, stored):
        return _store_edit(
            name,
            _generated_hunt_edit(name, body, stored, settings, rules),
            body.enabled,
            expected=text,
            user=user,
            registry=registry,
            rules=rules,
            settings=settings,
            response=response,
        )
    if not body.customers or not body.rules:
        raise ProblemError(422, "Name at least one customer and one rule", code="validation_error")
    _refuse_new_rule_names(body.rules, stored)
    config = body.to_config_dict(hunt_name=name)
    customers = hunt_customers(config)
    refuse_unheld_orgs(request, user, scopes_dict["hunt_write"], customers)
    if ORG_LISTS in stored:
        if set(customers) != set(hunt_customers(stored)):
            raise ProblemError(
                422,
                f"Hunt '{name}' has org lists, so its customers can't be changed here",
                code="validation_error",
            )
        config[ORG_LISTS] = stored[ORG_LISTS]
    config["rules"] = _rules_keeping_entries(body.rules, stored)
    if body.enabled is None and "enabled" in stored:
        config["enabled"] = stored["enabled"]
    # Destinations are linked through /alerts, never by an edit.
    if "alerts" in stored:
        config["alerts"] = stored["alerts"]
    _validate_hunt_config(config, settings, rules, _held_rules(stored))
    # A disabled hunt runs nothing, so one whose rule or target broke can still be switched off.
    if config.get("enabled", True) is not False:
        _check_hunt_will_run(
            config, settings, rules, held_tenant_ids(request, user, scopes_dict["hunt_write"])
        )
    _resolve_customers(request, config)
    return _store_edit(
        name,
        config,
        body.enabled,
        expected=text,
        user=user,
        registry=registry,
        rules=rules,
        settings=settings,
        response=response,
    )


@router.delete(
    "/{name}",
    status_code=204,
    dependencies=[Depends(require_action(scopes_dict["hunt_delete"]))],
)
def delete_hunt(
    name: str,
    user: CurrentUser,
    registry: HuntConfigReg,
    alert_registry: OptionalAlertDestRegistry,
    request: Request,
    response: Response,
):
    """Delete a hunt configuration, and the alert destinations only it uses.

    A production+team delete is routed to a review branch, so the runner keeps
    executing the hunt until that branch is merged. ``X-DFE-Review-Required`` says so.
    Its destinations stay, because the hunt still alerts to them. Once it is gone,
    only the destinations no other hunt names are left to remove, through
    ``DELETE /alerts/destinations/{name}``. 403 ``org_not_granted`` where the hunt reads an
    org the caller may not change, 409 ``conflict`` where it changed during the delete.
    """
    text, stored = _held_hunt(request, user, registry, name, scopes_dict["hunt_delete"])
    if is_generated_hunt(name, stored):
        raise ProblemError(
            409,
            f"Hunt '{name}' is written from rule feeds and goes when its source does. "
            "Disable it, or remove the rule groups",
            code="generated_hunt",
        )
    try:
        outcome = registry.delete(name, created_by=user.user_id, expected=text)
    except EditedMeanwhileError as exc:
        raise hunt_changed_meanwhile(name) from exc
    apply_review_headers(response, outcome)
    left: list[str] = []
    try:
        if alert_registry is not None:
            left = delete_destinations_owned_by_hunt(
                alert_registry,
                registry,
                name,
                named=alert_destination_names_from_config(stored),
                held=outcome is not None and outcome.review_required,
            )
    finally:
        detail = review_audit_detail(outcome)
        if left:
            detail = {**(detail or {}), "destinations_left": left}
        audit_resource_change(user.user_id, "hunt", name, "deleted", detail)


def _held_hunt(
    request: Request, user: CurrentUser, registry: HuntConfigReg, name: str, action: str
) -> tuple[str, dict[str, Any]]:
    """The text of the stored hunt *name* and the config in it, for a caller who may change it.

    Raises:
        ProblemError: 404 where it isn't stored, 409 ``file_unreadable`` where its file is
            damaged, 403 ``org_not_granted`` where it reads an org *action* doesn't reach,
            or names none and *action* is held to some orgs. The refusal names no org.
    """
    try:
        registry.get(name)
        text, stored = registry.read(name)
    except HuntConfigNotFoundError:
        raise ProblemError(404, f"Hunt '{name}' not found", code="not_found") from None
    except STORED_YAML_ERRORS as exc:
        raise ProblemError(
            409, f"Hunt '{name}' can't be read: {exc}", code="file_unreadable"
        ) from exc
    if stored is None:
        raise ProblemError(404, f"Hunt '{name}' not found", code="not_found")
    customers = hunt_customers(stored)
    of_no_org = not customers and held_org_names(request, user, action) is not None
    if of_no_org or unheld_orgs(request, user, action, customers):
        reason = f"hunt '{name}' reads an org '{action}' doesn't reach"
        audit_permission_denied(user.user_id, action, user.roles, reason)
        raise ProblemError(
            403, f"Hunt '{name}' reads an org you may not change", code="org_not_granted"
        )
    return text, stored


@router.put(
    "/{name}/alert-destinations/{destination}",
    status_code=204,
    dependencies=[Depends(require_action(scopes_dict["hunt_write"]))],
)
def link_alert_destination(
    name: str,
    destination: str,
    user: CurrentUser,
    registry: HuntConfigReg,
    alert_registry: OptionalAlertDestRegistry,
    request: Request,
    response: Response,
    dry_run: DryRun,
) -> None:
    """Add a stored alert destination to a hunt, which then notifies it.

    Repeating it changes nothing. A production+team write is routed to a review branch,
    so the hunt notifies the destination once that merges, and ``X-DFE-Review-Required``
    says so. 404 where the hunt or the destination isn't stored, 403 ``org_not_granted``
    where the hunt, or another that uses the destination, reads an org the caller may not
    change.
    """
    text, stored = _held_hunt(request, user, registry, name, scopes_dict["hunt_write"])
    if alert_registry is None:
        raise ProblemError(
            503,
            "Alert destination registry not initialized -- set "
            "DFE_ENGINE_HUNTS_ALERT_DESTINATIONS_DIR (hunts.alert_destinations_dir)",
            code="not_configured",
        )
    if destination not in alert_registry:
        raise ProblemError(404, f"Alert destination '{destination}' not found", code="not_found")
    if destination in alert_destination_names_from_config(stored):
        return
    refuse_other_orgs_hunts(
        request,
        user,
        scopes_dict["hunt_write"],
        registry,
        destination,
        alert_registry.owner(destination),
    )
    if dry_run:
        return
    try:
        outcome = add_destination_to_hunt(
            registry, name, destination, created_by=user.user_id, held=(text, stored)
        )
    except EditedMeanwhileError as exc:
        raise hunt_changed_meanwhile(name) from exc
    apply_review_headers(response, outcome)
    detail = {**(review_audit_detail(outcome) or {}), "destination_linked": destination}
    audit_resource_change(user.user_id, "hunt", name, "updated", detail)


@router.delete(
    "/{name}/alert-destinations/{destination}",
    status_code=204,
    dependencies=[Depends(require_action(scopes_dict["hunt_write"]))],
)
def unlink_alert_destination(
    name: str,
    destination: str,
    user: CurrentUser,
    registry: HuntConfigReg,
    alert_registry: OptionalAlertDestRegistry,
    request: Request,
    response: Response,
    dry_run: DryRun,
) -> None:
    """Take an alert destination off one hunt. The destination itself stays.

    A production+team write is routed to a review branch, so the hunt keeps notifying
    the destination until that merges, and ``X-DFE-Review-Required`` says so. 404 where
    the hunt isn't stored or doesn't name the destination, 403 ``org_not_granted`` where
    it reads an org the caller may not change.
    """
    text, stored = _held_hunt(request, user, registry, name, scopes_dict["hunt_write"])
    if destination not in alert_destination_names_from_config(stored):
        raise ProblemError(404, f"Hunt '{name}' doesn't notify '{destination}'", code="not_found")
    if dry_run:
        return
    try:
        outcome = remove_destination_from_hunt(
            registry, name, destination, created_by=user.user_id, held=(text, stored)
        )
    except EditedMeanwhileError as exc:
        raise hunt_changed_meanwhile(name) from exc
    apply_review_headers(response, outcome)
    held = outcome is not None and outcome.review_required
    if not held and alert_registry is not None:
        disown_destination(alert_registry, name, destination)
    detail = {**(review_audit_detail(outcome) or {}), "destination_unlinked": destination}
    audit_resource_change(user.user_id, "hunt", name, "updated", detail)


@router.post(
    "/{name}/run",
    response_model=HuntRunQueued,
    status_code=202,
    dependencies=[Depends(require_action(scopes_dict["hunt_execute"]))],
)
def trigger_hunt(
    name: str,
    user: CurrentUser,
    registry: HuntConfigReg,
    settings: Settings,
    request: Request,
) -> HuntRunQueued:
    """Queue an ad-hoc run: mark the hunt due now for the runner to claim.

    The pull model is kept. Nothing is pushed at the runner and no listener is added
    -- the fire is written into the coordination state, and the runner that is
    already running picks it up on its next poll, through the same claim that stops
    a hunt double-running. 202 says it is queued, not that it has run. The response
    carries the poll interval so the caller knows the longest wait before it starts.

    A hunt with no rate schedule is not something the runner ticks, so a queued run
    for one sits unclaimed. That is the schedule's shape, not a failure here.

    503 is reserved for ClickHouse being unreachable or short of the replicas a write
    needs, and the request can be sent again. Any other failure to write the request is
    a 500, so a bug here never reads as an outage. 403
    ``org_not_granted`` where the hunt reads an org the caller may not run it for.
    """
    _held_hunt(request, user, registry, name, scopes_dict["hunt_execute"])

    from dfe_engine.clickhouse.lease import is_quorum_refusal
    from dfe_engine.hunts.ch_coordinator import ChCoordinator

    fire = int(time.time())
    try:
        client, db = _data_database_client(settings)
        ChCoordinator(client, database=db).request_run(name, fire)
    except Exception as exc:
        if not (_clickhouse_unreachable(exc) or is_quorum_refusal(exc)):
            # A 503 here would claim ClickHouse is down when it is not.
            logger.exception("could not queue a hunt run", hunt=name, error=str(exc))
            raise ProblemError(
                500,
                "The run could not be queued and the cause was not a ClickHouse "
                "connection failure; the error is in the engine log",
                code="queue_failed",
            ) from exc
        logger.error("could not queue a hunt run", hunt=name, error=str(exc))
        raise ProblemError(
            503,
            "ClickHouse is unreachable or short of replicas, so the run could not be queued. "
            "Try again shortly.",
            code="coordination_unavailable",
        ) from exc

    audit_resource_change(user.user_id, "hunt", name, "run queued")
    return HuntRunQueued(
        hunt_name=name,
        requested_fire=fire,
        poll_seconds=settings.hunts.runner_poll_seconds,
    )
