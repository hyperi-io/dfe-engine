"""Rules router -- RuleCreationService create + validate + CRUD.

GET    /api/v1/rules              -> Paginated list (search)
POST   /api/v1/rules              -> Create rule via RuleCreationService
GET    /api/v1/rules/{name}    -> Rule detail
PUT    /api/v1/rules/{name}    -> Update rule
DELETE /api/v1/rules/{name}    -> Delete rule
POST   /api/v1/rules/validate     -> Validate SQL/CEL without creating
POST   /api/v1/rules/preview      -> Compile a condition and check it as a save would, saving nothing
POST   /api/v1/rules/import       -> Read a SELECT into a source and WHERE, saving nothing
POST   /api/v1/rules/from-hyperdx -> Create a rule from the SQL a Search view runs
"""

import functools
import itertools
import math
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field, model_validator
from scalo.api import ListQuery, Page, ProblemError, list_query, paginate, sort_by_order
from scalo.concurrency import run_blocking
from scalo.logger import logger

from dfe_engine.api.conventions import apply_search
from dfe_engine.api.deps import (
    CurrentUser,
    HuntConfigReg,
    OptionalHuntConfigReg,
    OptionalSourceReg,
    RuleReg,
    Settings,
    SourceReg,
    bound_account,
    held_tenant_ids,
    is_action_allowed,
    require_action,
)
from dfe_engine.api.errors import ErrorCode, empty_filter_refusal
from dfe_engine.api.review import (
    apply_review_headers,
    review_audit_detail,
    set_review_headers,
)
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.jit import API_KEY_SUBJECT_PREFIX
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.clickhouse.statements import CLICKHOUSE_DEFAULT_MAX_QUERY_SIZE
from dfe_engine.hunts.customers import hunt_tenant_ids
from dfe_engine.hunts.hunt_config_registry import HuntConfigNotFoundError, default_display_name
from dfe_engine.hunts.rule_condition import RuleCondition
from dfe_engine.hunts.rule_creation_service import (
    CostEstimate,
    RuleReading,
    service_from_settings,
)
from dfe_engine.hunts.rule_guard import source_label
from dfe_engine.hunts.rule_import import (
    DroppedPart,
    ImportRefusedError,
    RuleImport,
    import_select,
)
from dfe_engine.hunts.rule_model import Rule, RuleText, Severity, SeverityName
from dfe_engine.hunts.rule_registry import PendingRule, RuleNotFoundError
from dfe_engine.hunts.rule_sources import resolved_source, source_check
from dfe_engine.names import MAX_NAME_LENGTH, RuleName

router = APIRouter(prefix="/rules", tags=["Rules"], dependencies=[WRITE_TURN])

# The number a repeated saved-search name puts on the end of its rule id.
_ID_NUMBER = re.compile(r"-([0-9]+)$")

_REFUSED_RULE_RESPONSES: dict[int | str, dict] = {
    422: {
        "description": (
            "Refused, nothing written. The body failed validation (code validation_error). "
            "Or the hunt runner could not compile the rule -- its SQL does not parse as "
            "one SELECT, names no <db>.<table> source, names a source that is not a table "
            "name (letters, digits, '_' and '-'), has no WHERE to detect with, or "
            "calls a function that reads outside the row (url, s3, a dictionary) or sends "
            "it to another service (the ai* functions), or carries a CEL filter that "
            "does not transpile. A ``source`` that is not a registered source is refused, "
            "and so is a ``where_clause`` that is empty, carries a {...} placeholder or a "
            "time bound, or holds more than a row filter (code invalid_sql, the errors in "
            "sql_errors). "
            "Or a search left no filter once the time bounds the hunt window owns were taken "
            "out (code rule_empty_filter, the bounds taken out in dropped_bounds). "
            "Or the rule matches "
            "every event in its source (code rule_matches_everything, the source and "
            "detection WHERE in context)."
        ),
    },
}

_IMPORT_REFUSED_RESPONSES: dict[int | str, dict] = {
    422: {
        "description": (
            "Refused. The body failed validation (code validation_error), or the SELECT has "
            "a shape a rule cannot carry: GROUP BY, HAVING, a JOIN, a UNION, a WITH clause "
            "or a subquery in FROM (code import_refused, the reason in detail)."
        ),
    },
}


# -- Request/response models -----------------------------------


class _RuleWriteFields(RuleText):
    display_name: str | None = Field(
        default=None,
        description="Human-readable label (defaults from ``name`` when omitted on create)",
    )
    severity: Severity = Field(default="medium", description="low|medium|high|critical")
    user_sql: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Full detection query: SELECT ... FROM <db>.<table> WHERE ... "
            "(the FROM names the source table). Give this, ``where_clause`` or "
            "``condition``, one of the three. A rule saved this way has no ``condition``"
        ),
    )
    where_clause: str | None = Field(
        default=None,
        description=(
            "The row filter on the table of ``source``, written as the part after WHERE, "
            "with no time bound and no {...} placeholder, since the time window comes from "
            "the hunt schedule. Give this, ``user_sql`` or ``condition``, one of the three"
        ),
    )
    condition: RuleCondition | None = Field(
        default=None,
        description=(
            "The rule's structured condition, which the engine compiles to its SQL and stores "
            "with it, so the builder reopens on it. Reads the table of ``source``. "
            "Give this, ``user_sql`` or ``where_clause``, one of the three"
        ),
    )
    cel_filter: str | None = Field(default=None, description="CEL expression filter")
    hunt_name: str | None = Field(default=None, description="Parent hunt name")
    source: str | None = Field(
        default=None,
        description=(
            "Source label (e.g. windows_audit). A label no registered source carries is refused"
        ),
    )
    estimate_cost: bool = Field(
        default=True,
        description=(
            "Return the alert-volume preview's measurement as cost_estimate. The preview "
            "and its warnings on the rule follow the deployment's detection guard either way."
        ),
    )
    cost_window_minutes: int | None = Field(
        default=None,
        description=(
            "Lookback window in minutes the preview counts over. Absent or 0 uses the "
            "deployment's preview window."
        ),
    )

    @model_validator(mode="after")
    def _detection_is_written_once(self) -> _RuleWriteFields:
        written = [
            name
            for name, value in (
                ("user_sql", self.user_sql),
                ("where_clause", self.where_clause),
                ("condition", self.condition),
            )
            if value is not None
        ]
        if len(written) != 1:
            raise ValueError("give 'user_sql', 'where_clause' or 'condition', one of the three")
        return self


class RuleCreateRequest(_RuleWriteFields):
    """Create a hunt rule via RuleCreationService."""

    name: RuleName = Field(description="Rule file name (YAML stem); must be unique")

    source_type: Literal["raw"] = Field(
        default="raw",
        description="'raw' (plain SQL). SQL a Search view renders goes to POST /rules/from-hyperdx",
    )

    @model_validator(mode="after")
    def _compiled_detection_names_its_source(self) -> RuleCreateRequest:
        if (self.condition is not None or self.where_clause is not None) and not self.source:
            raise ValueError(
                "a where_clause or condition reads a source's table, so name the source"
            )
        return self


class RuleUpdateRequest(_RuleWriteFields):
    """Update an existing hunt rule (re-runs creation pipeline, and ``source_type`` is not accepted)."""

    model_config = {"extra": "ignore"}


class SqlValidationRequest(BaseModel):
    """Body for validating a rule's SQL."""

    sql: str = Field(description="Full SELECT ... FROM ... query to validate")


class SqlValidationError(BaseModel):
    """One error in rule SQL, with where it is and a suggested fix."""

    message: str
    position: int | None = None
    suggestion: str | None = None
    clickhouse_code: int | None = Field(
        default=None, description="ClickHouse's error code, when the message restates its error"
    )
    clickhouse_error: str | None = Field(
        default=None, description="ClickHouse's error name, when the message restates its error"
    )


class SqlValidationResponse(BaseModel):
    """Whether rule SQL is valid, and its errors."""

    valid: bool
    errors: list[SqlValidationError] = Field(default_factory=list)


class RulePreviewRequest(RuleText):
    """A condition to compile and check as a save would, without saving it."""

    source: str = Field(description="Source label whose table the condition reads")
    condition: RuleCondition
    cel_filter: str | None = Field(default=None, description="CEL expression ANDed in, as on save")
    cost_window_minutes: int | None = Field(
        default=None,
        description=(
            "Lookback window in minutes the volume preview counts over. Absent or 0 uses the "
            "deployment's preview window."
        ),
    )
    name: str | None = Field(
        default=None,
        description=(
            "The rule being edited. The volume preview then counts the orgs of the hunts "
            "that run it and of the hunt it names, as its save would"
        ),
    )
    hunt_name: str | None = Field(
        default=None,
        description="The hunt the rule names as its own, which the count follows. Defaults to the stored rule's",
    )


class RulePreviewResponse(BaseModel):
    """What a save of the condition would compile to and find, and nothing written."""

    user_sql: str = Field(
        description="The rule SQL the condition compiles to, empty when it does not"
    )
    source_db: str | None = None
    source_table: str | None = None
    where_clause: str = Field(description="The detection WHERE the rule would store")
    sql_errors: list[SqlValidationError] = Field(
        default_factory=list, description="Why a save would be refused as invalid"
    )
    matches_everything: str | None = Field(
        default=None,
        description="Why a save would be refused for matching every event, when it would",
    )
    cost_estimate: CostEstimate | None = None


class RuleResponse(BaseModel):
    """A detection rule as the API returns it."""

    name: str = Field(description="Rule file name (YAML stem)")
    display_name: str = Field(description="Human-readable rule label")
    severity: str
    source_db: str | None = None
    source_table: str | None = None
    where_clause: str
    cel_filter: str | None = None
    condition: RuleCondition | None = Field(
        default=None,
        description="The structured condition the SQL was compiled from, absent for a rule written as SQL",
    )
    original_sql: str
    hunt_name: str | None = None
    source: str | None = None
    warnings: list[str] = Field(default_factory=list)
    sql_errors: list[SqlValidationError] = Field(default_factory=list)
    created_at: str


class RuleSummary(BaseModel):
    """A detection rule in a listing."""

    name: str = Field(description="Rule file name (YAML stem)")
    display_name: str
    severity: str
    source: str | None = None
    source_db: str | None = None
    source_table: str | None = None
    hunt_name: str | None = None
    created_at: str


class RuleCreateResponse(BaseModel):
    """The created rule, what sanitising changed, and what the rule is estimated to cost."""

    rule: RuleResponse
    sanitize_summary: dict = Field(default_factory=dict)
    sql_errors: list[SqlValidationError] = Field(default_factory=list)
    cost_estimate: CostEstimate | None = None


class RuleImportRequest(BaseModel):
    """A SELECT to read into a source and a WHERE clause."""

    model_config = {"extra": "forbid"}

    sql: str = Field(
        min_length=1,
        max_length=CLICKHOUSE_DEFAULT_MAX_QUERY_SIZE,
        description=(
            "One ClickHouse SELECT of a single table, at most "
            f"{CLICKHOUSE_DEFAULT_MAX_QUERY_SIZE} characters, ClickHouse's default "
            "max_query_size"
        ),
    )


class DroppedPartResponse(BaseModel):
    """One piece of the SELECT the rule does not keep."""

    kind: str = Field(
        description=(
            "columns, order_by, limit, offset, settings, format, distinct, time_bound "
            "or time_placeholder"
        )
    )
    text: str = Field(description="The piece as written")


class RuleImportResponse(BaseModel):
    """What a SELECT becomes as a rule's fields. Nothing is saved."""

    source: str | None = Field(
        default=None,
        description="The registered source the FROM names. Null when the author must pick one",
    )
    needs_source: bool = Field(  # noqa: V107
        description="True when the author must pick a source to save"
    )
    from_table: str = Field(description="The FROM as written, or the placeholders it was")
    where_clause: str = Field(
        description="The row filter with the time window removed, empty when nothing is left"
    )
    dropped: list[DroppedPartResponse] = Field(
        default_factory=list, description="Everything in the SELECT the rule does not keep"
    )
    warnings: list[str] = Field(
        default_factory=list, description="What to look at before saving the fields"
    )


class RuleFromHyperdxRequest(RuleText):
    """Create a hunt rule from the SQL a Search view runs.

    Search renders the view to ``raw_sql`` and sends it here. The create
    pipeline strips the UI meta (time bounds, LIMIT, ``__hdx_time_bucket``,
    SETTINGS) via the dfe-hyperdx sanitizer, and the engine derives a unique rule id
    from the saved-search name. The caller gets that id back and opens
    ``/rules/{id}`` -- no id to invent, no IndexedDB round-trip.
    """

    model_config = {"extra": "forbid"}

    raw_sql: str = Field(
        min_length=1,
        description="The ClickHouse SELECT the Search view renders to",
    )
    saved_search_name: str | None = Field(
        default=None, description="Search saved-search name; seeds the rule id and label"
    )
    severity: Severity = Field(default="medium", description="low|medium|high|critical")
    hunt_name: str | None = Field(default=None, description="Parent hunt name")
    source: str | None = Field(default=None, description="Source label (e.g. windows_audit)")


class RuleFromHyperdxResponse(BaseModel):
    """The rule created from a Search query."""

    id: str = Field(description="Created rule id (YAML stem); open at /rules/{id}")
    display_name: str
    sanitize_summary: dict = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    sql_errors: list[SqlValidationError] = Field(default_factory=list)


class RuleFromSearchCheck(BaseModel):
    """A search that would make a rule."""

    valid: Literal[True] = Field(default=True, description="Always true: a refusal is a 422")
    warnings: list[str] = Field(
        default_factory=list, description="What to look at before creating the rule"
    )


# -- Endpoints ------------------------------------------------


_SEARCH_FIELDS = ("name", "display_name", "source", "hunt_name", "severity")


RulesList = Annotated[
    ListQuery,
    Depends(
        list_query(
            order_by=("name", "display_name", "severity", "source", "hunt_name", "created_at"),
            tiebreak="name",
            search=_SEARCH_FIELDS,
        )
    ),
]


@router.get(
    "",
    response_model=Page[RuleSummary],
    dependencies=[Depends(require_action(scopes_dict["rule_read"]))],
)
def list_rules(
    user: CurrentUser,
    registry: RuleReg,
    sources: OptionalSourceReg,
    query: RulesList,
    severity: SeverityName | None = Query(None, description="Filter by severity"),
    source: str | None = Query(None, description="Filter by source label"),
):
    """List detection rules with pagination and search.

    A stored rule with no registered source whose table is a registered source's label is
    listed under that source. One that names none lists with its stored source as it is.
    """
    raw = _with_resolved_sources(registry.list_rules(), sources)

    if severity is not None:
        sev = severity.lower()
        raw = [row for row in raw if row.get("severity", "").lower() == sev]
    if source is not None:
        raw = [row for row in raw if row.get("source") == source]

    raw = apply_search(raw, query.search, _SEARCH_FIELDS)
    raw = sort_by_order(raw, query.order_by)

    summaries = [RuleSummary.model_validate(row) for row in raw]
    return paginate(summaries, query, bound={"severity": severity, "source": source})


@router.post(
    "",
    response_model=RuleCreateResponse,
    status_code=201,
    responses=_REFUSED_RULE_RESPONSES,
    dependencies=[Depends(require_action(scopes_dict["rule_write"]))],
)
def create_rule(
    body: RuleCreateRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    sources: SourceReg,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
):
    """Create a new hunt rule via RuleCreationService.

    The rule is written as SQL, as a ``where_clause`` on ``source``, or as a structured
    ``condition``, which the engine compiles to the SQL and stores with it. A named
    ``source`` must be a registered source. The service applies CEL->SQL transpilation,
    validates column references, and optionally estimates query cost. A rule whose SQL
    the hunt runner could not compile is refused with 422. A ``_json`` path the source's
    recent rows never carried comes back as a warning. The cost preview counts only the
    orgs the hunts running the rule read, cut to the orgs its author may read.

    A production+team write is routed to a review branch instead of the branch the
    runner git-syncs, and the ``X-DFE-Review-Required`` header says so.
    """
    from dfe_engine.hunts.rule_creation_service import RuleCreateRequest as SvcRequest

    if registry.name_exists(body.name):
        raise ProblemError(409, f"Rule '{body.name}' already exists", code="conflict")

    service = _rule_service(settings, sources)
    display = (
        body.display_name if body.display_name is not None else default_display_name(body.name)
    )

    svc_request = SvcRequest(
        name=display,
        severity=body.severity,
        source_type=body.source_type,
        user_sql=body.user_sql,
        where_clause=body.where_clause,
        condition=body.condition,
        cel_filter=body.cel_filter,
        hunt_name=body.hunt_name,
        source=body.source,
        estimate_cost=body.estimate_cost,
        cost_window_minutes=body.cost_window_minutes,
    )

    fence = _preview_tenant_ids(request, user, hunts, body.name, body.hunt_name)
    result = service.create_rule(svc_request, body.name, tenant_ids=fence)
    _refuse_uncompilable(result)
    _refuse_matches_everything(result)
    outcome = registry.save(result.rule, created_by=user.user_id)
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "rule", body.name, "created", review_audit_detail(outcome))
    return _build_create_response(result)


@router.post(
    "/import",
    summary="Import a SELECT as a Rule's Fields",
    response_model=RuleImportResponse,
    responses=_IMPORT_REFUSED_RESPONSES,
    dependencies=[Depends(require_action(scopes_dict["rule_validate"]))],
)
def import_rule(
    body: RuleImportRequest, user: CurrentUser, settings: Settings, sources: SourceReg
) -> RuleImportResponse:
    """Read a SELECT into the source and WHERE clause a rule is saved with, saving nothing.

    The FROM becomes ``source`` when its table is a registered source. Otherwise
    ``source`` is null and the caller picks one. The column list, ORDER BY, LIMIT, SETTINGS,
    a ``{timestamp_condition}`` placeholder and time bounds on timestamp columns are dropped
    and listed in ``dropped``. GROUP BY, HAVING, a JOIN, a UNION, a WITH clause and a
    subquery in FROM are refused with 422 ``import_refused``.
    """
    return _import_response(_read_select(body.sql, settings, sources))


@router.post(
    "/from-hyperdx",
    summary="Create Rule From Search",
    response_model=RuleFromHyperdxResponse,
    status_code=201,
    responses=_REFUSED_RULE_RESPONSES,
    dependencies=[Depends(require_action(scopes_dict["rule_write"]))],
)
async def create_rule_from_hyperdx(
    body: RuleFromHyperdxRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
    sources: OptionalSourceReg,
):
    """Create a hunt rule from the SQL a Search view renders to.

    Wraps the create pipeline with ``source_type='hyperdx'`` and auto-derives a
    unique rule id from the saved-search name, so the caller need not supply one.
    A view whose SQL the hunt runner could not compile, or that matches every
    event, is refused with 422. RBAC: ``rule:write`` (data_analyst) --
    ``org_viewer`` has neither this grant nor the UI button.
    ``POST /rules/from-hyperdx/validate`` runs the same checks and writes nothing.

    A create is safe to send again. Where a rule the caller may read already has this
    saved-search name, table, condition, severity, hunt and source, that rule comes back
    as it stands, with 201 and nothing written, and a warning that its alert volume was not
    measured again. A difference in any of them makes a new rule. In production+team a rule
    waiting on a review branch counts too, and ``X-DFE-Review-Required`` is set for it.
    """
    return await run_blocking(
        functools.partial(
            _create_rule_from_sql, body, user, settings, registry, request, response, hunts, sources
        )
    )


@router.post(
    "/from-hyperdx/validate",
    summary="Validate Rule From Search",
    response_model=RuleFromSearchCheck,
    responses=_REFUSED_RULE_RESPONSES,
    dependencies=[Depends(require_action(scopes_dict["rule_validate"]))],
)
async def validate_rule_from_hyperdx(
    body: RuleFromHyperdxRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    request: Request,
    hunts: OptionalHuntConfigReg,
    sources: OptionalSourceReg,
):
    """Check the SQL a Search view renders to as ``POST /rules/from-hyperdx`` would, writing nothing.

    Runs every check a create runs and answers the same 422 refusals, including
    ``rule_empty_filter``. A search that would save answers 200. Nothing is written and
    no alert-volume preview runs, so a Search view can ask before the user presses Create.
    An engine without this route answers 404, which is how a caller tells it is older.
    """
    return await run_blocking(
        functools.partial(
            _validate_search_rule, body, user, settings, registry, request, hunts, sources
        )
    )


def _validate_search_rule(
    body: RuleFromHyperdxRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    request: Request,
    hunts: OptionalHuntConfigReg,
    sources: Any,
) -> RuleFromSearchCheck:
    """The ClickHouse half of ``validate_rule_from_hyperdx``, on a worker thread."""
    service, reading = _read_search_rule(body, settings, sources, measure_volume=False)
    rule_id = _unique_rule_id(registry, body.saved_search_name, ())
    result = _check_search_rule(service, reading, rule_id, user, request, hunts)
    return RuleFromSearchCheck(warnings=[*result.rule.warnings, *result.json_path_warnings])


def _check_search_rule(
    service: Any,
    reading: RuleReading,
    rule_id: str,
    user: CurrentUser,
    request: Request,
    hunts: OptionalHuntConfigReg,
):
    """Run the create pipeline on a search's SQL and refuse it as a create would.

    A search with no name takes its label from *rule_id*.

    Returns:
        The pipeline's result.

    Raises:
        ProblemError: 422, as ``_refuse_uncompilable`` and ``_refuse_matches_everything`` raise.
    """
    named = {"name": reading.request.name or default_display_name(rule_id)}
    reading = replace(reading, request=reading.request.model_copy(update=named))
    fence = _preview_tenant_ids(request, user, hunts, rule_id, reading.request.hunt_name)
    result = service.check_reading(reading, rule_id, tenant_ids=fence)
    _refuse_uncompilable(result)
    _refuse_matches_everything(result)
    return result


def _read_search_rule(
    body: RuleFromHyperdxRequest, settings: Settings, sources: Any, *, measure_volume: bool
):
    """Read a search's SQL into the rule a create would store, checking nothing yet.

    With *sources*, a ``source`` the body names must be registered and the SQL must read its table.

    Returns:
        The service, and the reading it checks.
    """
    from dfe_engine.hunts.rule_creation_service import RuleCreateRequest as SvcRequest

    service = _rule_service(settings, sources)
    svc_request = SvcRequest(
        name=body.saved_search_name or "",
        severity=body.severity,
        source_type="hyperdx",
        user_sql=body.raw_sql,
        hunt_name=body.hunt_name,
        source=body.source,
        measure_volume=measure_volume,
    )
    return service, service.read_request(svc_request)


def _create_rule_from_sql(
    body: RuleFromHyperdxRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
    sources: Any,
) -> RuleFromHyperdxResponse:
    """The deploy-repo and ClickHouse half of ``create_rule_from_hyperdx``, on a worker thread."""
    bases = _rule_id_bases(body.saved_search_name)
    service, reading = _read_search_rule(body, settings, sources, measure_volume=True)
    repeats, may_tell = _repeat_test(body, reading, hunts, sources, request, user)
    pending = registry.pending_creates(
        lambda name: _id_number(name, bases) is not None, reading.parsed.where_clause, repeats
    )
    # Looked for before ClickHouse is asked, since a retry follows a create too slow for its caller.
    stored = _rules_named(registry, bases, reading.parsed.where_clause)
    repeat = _repeated_rule(stored, pending, bases, repeats, may_tell)
    if repeat is not None:
        rule, branch = repeat
        checked = service.check_reading(reading, rule.rule_id, ask_clickhouse=False)
        _refuse_uncompilable(checked)
        _refuse_matches_everything(checked)
        logger.info("Create from a search repeated a rule", rule_id=rule.rule_id, branch=branch)
        set_review_headers(response, review_required=branch is not None, pr_url=None)
        return RuleFromHyperdxResponse(
            id=rule.rule_id,
            display_name=rule.name,
            sanitize_summary=reading.sanitize_summary,
            warnings=[*rule.warnings, _repeat_warning(branch)],
        )
    waiting = {held.name for held in pending}
    if hunts is not None:
        # A hunt in review would run whichever rule holds the name once it merged.
        waiting |= hunts.rule_names_in_review(bases)
    rule_id = _unique_rule_id(registry, body.saved_search_name, waiting)
    result = _check_search_rule(service, reading, rule_id, user, request, hunts)
    outcome = registry.save(result.rule, created_by=user.user_id)
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "rule", rule_id, "created", review_audit_detail(outcome))
    return RuleFromHyperdxResponse(
        id=rule_id,
        display_name=result.rule.name,
        sanitize_summary=result.sanitize_summary or {},
        warnings=[*result.rule.warnings, *result.volume_warnings, *result.json_path_warnings],
        sql_errors=_map_sql_errors(result.sql_errors or []),
    )


@router.post(
    "/validate",
    response_model=SqlValidationResponse,
    dependencies=[Depends(require_action(scopes_dict["rule_validate"]))],
)
def validate_rule_sql(
    body: SqlValidationRequest,
    user: CurrentUser,
    settings: Settings,
):
    """Validate a detection query (SELECT ... FROM ...) without creating a rule.

    Returns any syntax errors or validation issues found.
    """
    service = _rule_service(settings)
    errors = service.validate_sql(body.sql)

    return SqlValidationResponse(valid=len(errors) == 0, errors=_map_sql_errors(errors))


@router.post(
    "/preview",
    response_model=RulePreviewResponse,
    dependencies=[Depends(require_action(scopes_dict["rule_validate"]))],
)
def preview_rule(
    body: RulePreviewRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    sources: SourceReg,
    request: Request,
    hunts: OptionalHuntConfigReg,
) -> RulePreviewResponse:
    """Compile a condition and check it exactly as a save would, writing nothing.

    Runs the creation pipeline of ``POST /rules`` (compile, parse, the forbidden-keyword
    and column checks, the matches-everything check and the alert-volume preview) under the
    same org fence, and stops before the save. A condition the save would refuse comes back
    with 200 and its reasons in ``sql_errors`` or ``matches_everything``, so a builder can
    show them as the author edits. A body that is not a condition at all is 422.
    """
    from dfe_engine.hunts.rule_creation_service import RuleCreateRequest as SvcRequest

    rule_id = body.name or "preview"
    hunt_name = body.hunt_name
    if hunt_name is None and body.name:
        # An update keeps the stored rule's hunt when the body names none, so the preview does.
        try:
            hunt_name = registry.get(body.name).hunt_name
        except RuleNotFoundError:
            pass
    svc_request = SvcRequest(
        name=rule_id,
        source=body.source,
        condition=body.condition,
        cel_filter=body.cel_filter,
        hunt_name=hunt_name,
        cost_window_minutes=body.cost_window_minutes,
    )
    fence = _preview_tenant_ids(request, user, hunts, body.name or "", hunt_name)
    result = _rule_service(settings, sources).create_rule(svc_request, rule_id, tenant_ids=fence)
    return RulePreviewResponse(
        user_sql=result.rule.original_sql,
        source_db=result.rule.source_db,
        source_table=result.rule.source_table,
        where_clause=result.rule.where_clause,
        sql_errors=_save_blockers(result),
        matches_everything=result.matches_everything,
        cost_estimate=result.cost_estimate,
    )


@router.get(
    "/{name}",
    response_model=RuleResponse,
    dependencies=[Depends(require_action(scopes_dict["rule_read"]))],
)
def get_rule(
    name: str, user: CurrentUser, registry: RuleReg, settings: Settings, sources: OptionalSourceReg
):
    """Get a detection rule by file name.

    A stored rule with no source whose table is a registered source's label is returned
    under that source.
    """
    try:
        rule = registry.get(name)
    except RuleNotFoundError:
        raise ProblemError(404, f"Rule '{name}' not found", code="not_found") from None
    sql_errors = _sql_errors_for_original_sql(settings, rule.original_sql)
    return _rule_to_response(
        rule, sql_errors=sql_errors, source=_resolved(rule.source, rule.source_table, sources)
    )


@router.put(
    "/{name}",
    response_model=RuleCreateResponse,
    responses=_REFUSED_RULE_RESPONSES,
    dependencies=[Depends(require_action(scopes_dict["rule_write"]))],
)
def update_rule(
    name: str,
    body: RuleUpdateRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    sources: SourceReg,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
):
    """Replace a detection rule (re-runs creation pipeline, preserves created_at).

    The replacement is written as SQL, a ``where_clause`` or a ``condition``, as on
    create, and a rule replaced with SQL or a WHERE no longer carries a condition. With
    no ``source`` in the body the stored one stands, read as the registered source its
    table names when it names none. A source the body sets or changes must be registered,
    and SQL on a registered source must read its table. A stored source no longer
    registered is not checked, so the rule stays editable.

    A replacement the hunt runner could not compile is refused with 422 and the
    stored rule is left as it was. A production+team write is routed to a review
    branch instead of the branch the runner git-syncs, and the
    ``X-DFE-Review-Required`` header says so.
    """
    try:
        existing = registry.get(name)
    except RuleNotFoundError:
        raise ProblemError(404, f"Rule '{name}' not found", code="not_found") from None

    from dfe_engine.hunts.rule_creation_service import RuleCreateRequest as SvcRequest

    changes_source = body.source is not None and body.source != existing.source
    effective_display = body.display_name if body.display_name is not None else existing.name
    effective_source = (
        body.source
        if body.source is not None
        else _resolved(existing.source, existing.source_table, sources)
    )
    # A kept source still registered is checked as a new one, and one no longer registered is not, so the rule stays editable.
    kept_registered = bool(effective_source) and source_check(sources)(effective_source or "")
    service = _rule_service(settings, sources if (changes_source or kept_registered) else None)
    effective_hunt = body.hunt_name if body.hunt_name is not None else existing.hunt_name
    svc_request = SvcRequest(
        name=effective_display,
        severity=body.severity,
        source_type="raw",
        user_sql=body.user_sql,
        where_clause=body.where_clause,
        condition=body.condition,
        cel_filter=body.cel_filter,
        hunt_name=effective_hunt,
        source=effective_source,
        estimate_cost=body.estimate_cost,
        cost_window_minutes=body.cost_window_minutes,
    )
    fence = _preview_tenant_ids(request, user, hunts, name, effective_hunt)
    result = service.create_rule(svc_request, name, tenant_ids=fence)
    _refuse_uncompilable(result)
    _refuse_matches_everything(result)
    updated = result.rule.model_copy(
        update={"created_at": existing.created_at, "name": effective_display},
    )
    outcome = registry.save(updated, created_by=user.user_id)
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "rule", name, "updated", review_audit_detail(outcome))
    return _build_create_response(result.model_copy(update={"rule": updated}))


@router.delete(
    "/{name}",
    status_code=204,
    dependencies=[Depends(require_action(scopes_dict["rule_delete"]))],
)
def delete_rule(
    name: str,
    user: CurrentUser,
    registry: RuleReg,
    hunt_registry: HuntConfigReg,
    response: Response,
):
    """Delete a detection rule.

    A production+team delete is routed to a review branch, so the runner keeps
    compiling the rule until that branch is merged, which ``X-DFE-Review-Required`` says.
    """
    used_by = hunt_registry.hunt_names_referencing_rule(name)
    if used_by:
        hunts = ", ".join(sorted(used_by))
        raise ProblemError(409, f"Rule '{name}' is referenced by hunt(s): {hunts}", code="conflict")
    try:
        outcome = registry.delete(name, created_by=user.user_id)
    except RuleNotFoundError:
        raise ProblemError(404, f"Rule '{name}' not found", code="not_found") from None
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "rule", name, "deleted", review_audit_detail(outcome))


# -- Helpers --------------------------------------------------


def _rule_service(settings: Settings, sources: Any = None):
    """The creation service every rule check and save runs through.

    Args:
        settings: The engine settings.
        sources: The source registry. With it a rule naming a label it does not carry is refused.
    """
    return service_from_settings(
        settings, is_source=source_check(sources) if sources is not None else None
    )


def _resolved(source: str | None, source_table: str | None, sources: Any) -> str | None:
    """The registered source a stored rule reads, else the source it stored."""
    if sources is None:
        return source
    return resolved_source(source, source_table, source_check(sources)) or source


def _with_resolved_sources(rows: list[dict], sources: Any) -> list[dict]:
    """The registry's rows, each under the registered source it reads."""
    return [
        {**row, "source": _resolved(row.get("source"), row.get("source_table"), sources)}
        for row in rows
    ]


def _read_select(sql: str, settings: Settings, sources: Any) -> RuleImport:
    """Read a SELECT into a rule's fields, or answer 422 ``import_refused`` with the reason."""
    try:
        return import_select(
            sql,
            is_source=source_check(sources),
            data_database=settings.clickhouse.effective_data_database,
        )
    except ImportRefusedError as exc:
        raise ProblemError(422, str(exc), code=ErrorCode.IMPORT_REFUSED) from exc


def _dropped(part: DroppedPart) -> DroppedPartResponse:
    return DroppedPartResponse(kind=part.kind, text=part.text)


def _import_response(imported: RuleImport) -> RuleImportResponse:
    return RuleImportResponse(
        source=imported.source,
        needs_source=imported.source is None,
        from_table=imported.from_table,
        where_clause=imported.where_clause,
        dropped=[_dropped(part) for part in imported.dropped],
        warnings=imported.warnings,
    )


def _hunts_of_rule(hunts: Any, rule: str, hunt_name: str | None) -> list[dict[str, Any]]:
    """The stored hunts that run a rule, and the one it names as its own."""
    if hunts is None:
        return []
    named = set(hunts.hunt_names_referencing_rule(rule))
    if hunt_name:
        named.add(hunt_name)
    definitions = []
    for name in sorted(named):
        try:
            definitions.append(hunts.get(name))
        except HuntConfigNotFoundError:
            continue
    return definitions


def _repeat_warning(branch: str | None) -> str:
    """What a repeated create tells the author it left undone."""
    if branch is None:
        return (
            "This rule was already saved, so no new one was made. Its alert volume was not "
            "measured again."
        )
    return (
        f"A rule for this search is already waiting for review (branch {branch}), so no new one "
        "was made. Its alert volume was not measured again."
    )


def _repeat_test(
    body: RuleFromHyperdxRequest,
    reading: RuleReading,
    hunts: Any,
    sources: Any,
    request: Request,
    user: CurrentUser,
) -> tuple[Callable[[Rule], bool], Callable[[Rule, PendingRule | None], bool]]:
    """Whether a rule is one this create would write again, and whether the caller may be told of it.

    Only a caller ``GET /rules/{name}`` answers is told of one. A caller held to some orgs
    is not told of a rule a hunt runs over any other org. Whose orgs a waiting rule's own
    hunt reads is unknown until main holds the hunt, so only the rule's author is told of it.
    An account made after the rule is not its author, whatever its name.

    Returns:
        A test of a rule, and a test of a rule and what it waits on, None when it is on main.
    """
    parsed = reading.parsed
    asked = (
        parsed.source_db,
        parsed.source_table,
        parsed.where_clause,
        body.severity,
        body.hunt_name or None,
        # A console save fills in the source a create may leave out.
        _resolved(body.source, parsed.source_table, sources) or None,
    )
    # A stored label is read back without its outer spaces.
    label = (body.saved_search_name or "").strip()
    readable = is_action_allowed(request, user, scopes_dict["rule_read"])
    held = held_tenant_ids(request, user, scopes_dict["rule_read"]) if readable else None
    made = _caller_made_at(request, user.user_id)

    def repeats(rule: Rule) -> bool:
        stored = (
            rule.source_db,
            rule.source_table,
            rule.where_clause,
            rule.severity,
            rule.hunt_name or None,
            _resolved(rule.source, rule.source_table, sources) or None,
        )
        if not (readable and parsed.source_table and parsed.where_clause) or stored != asked:
            return False
        return rule.name == (label or default_display_name(rule.rule_id))

    def may_tell(rule: Rule, pending: PendingRule | None) -> bool:
        own = rule.hunt_name
        if held is None:
            return True
        unseen = pending is not None and own and (hunts is None or not hunts.exists(own))
        if unseen and (pending.actor != user.user_id or pending.committed_at < made):
            return False
        return _runs_within(_hunts_of_rule(hunts, rule.rule_id, own), held)

    return repeats, may_tell


def _caller_made_at(request: Request, user_id: str) -> float:
    """When the account or API key *user_id* names was made, infinity when that is unknown."""
    if user_id.startswith(API_KEY_SUBJECT_PREFIX):
        holder = request.app.state.api_key_store.get(user_id.removeprefix(API_KEY_SUBJECT_PREFIX))
    else:
        holder = bound_account(request, user_id)
    if holder is None or not holder.created_at:
        return math.inf
    return datetime.fromisoformat(holder.created_at).timestamp()


def _repeated_rule(
    stored: Iterable[Rule],
    pending: Sequence[PendingRule],
    bases: Sequence[str],
    repeats: Callable[[Rule], bool],
    may_tell: Callable[[Rule, PendingRule | None], bool],
) -> tuple[Rule, str | None] | None:
    """The rule *repeats* and *may_tell* accept and the review branch it waits on, or None.

    The *stored* rules on main come before *pending*, which hold only those *repeats*
    accepted, and a lower number comes first.
    """
    for rule in stored:
        if repeats(rule) and may_tell(rule, None):
            return rule, None
    for held in sorted(pending, key=lambda rule: _id_number(rule.name, bases) or 0):
        if held.rule is not None and may_tell(held.rule, held):
            return held.rule, held.branch
    return None


def _rules_named(registry: RuleReg, bases: Sequence[str], where: str) -> Iterator[Rule]:
    """The rules on main with the condition *where* and an id made from *bases*, lowest number first.

    Every stored name is looked at, since a deleted rule leaves a gap in the numbering.
    """
    numbered = [(_id_number(name, bases), name) for name in registry.names()]
    for _, name in sorted((number, name) for number, name in numbered if number is not None):
        rule = registry.get_storing(name, where)
        if rule is not None:
            yield rule


def _runs_within(hunts: list[dict[str, Any]], tenant_ids: list[str]) -> bool:
    """Whether every hunt reads only these orgs. One whose orgs can't be told does not."""
    for hunt in hunts:
        reads, unresolved = hunt_tenant_ids(hunt)
        if unresolved or not reads or not set(reads) <= set(tenant_ids):
            return False
    return True


def _preview_tenant_ids(
    request: Request, user: CurrentUser, hunts: Any, rule: str, hunt_name: str | None
) -> list[str] | None:
    """The orgs a rule write's volume preview counts, or None for every org.

    A rule a hunt runs, or names as its hunt, is counted over those hunts' customers,
    as the compiled statements read them. Every rule is held to the orgs its author
    may read as well, so a count never reports another org's rows.

    Args:
        request: The request, for the role definitions and the org registry.
        user: The rule's author.
        hunts: The hunt registry, or None where the deployment carries none.
        rule: The rule's name.
        hunt_name: The hunt the rule names as its own, if any.

    Returns:
        The tenant ids, sorted, or None when the author reads every org and no hunt
        runs the rule.
    """
    readable = held_tenant_ids(request, user, scopes_dict["rule_write"])
    running = _hunts_of_rule(hunts, rule, hunt_name)
    if not running:
        return readable
    hunt_ids = {tenant for hunt in running for tenant in hunt_tenant_ids(hunt)[0]}
    if readable is None:
        return sorted(hunt_ids)
    return sorted(hunt_ids & set(readable))


def _sql_errors_for_original_sql(settings: Settings, original_sql: str) -> list[SqlValidationError]:
    if not original_sql.strip():
        return []
    service = _rule_service(settings)
    return _map_sql_errors(service.validate_sql(original_sql))


def _rule_to_response(
    rule,
    *,
    sql_errors: list[SqlValidationError] | None = None,
    volume_warnings: list[str] | None = None,
    source: str | None = None,
) -> RuleResponse:
    """A rule as the API returns it, with the create-time readings beside its stored warnings.

    ``source`` overrides the stored one, which a rule saved before sources were registered
    takes from its table.
    """
    return RuleResponse(
        name=rule.rule_id,
        display_name=rule.name,
        severity=rule.severity,
        source_db=rule.source_db,
        source_table=rule.source_table,
        where_clause=rule.where_clause,
        cel_filter=rule.cel_filter,
        condition=rule.condition,
        original_sql=rule.original_sql,
        hunt_name=rule.hunt_name,
        source=source if source is not None else rule.source,
        warnings=[*rule.warnings, *(volume_warnings or [])],
        sql_errors=sql_errors or [],
        created_at=rule.created_at,
    )


def _map_sql_errors(errors) -> list[SqlValidationError]:
    return [
        SqlValidationError(
            message=e.message,
            position=getattr(e, "position", None),
            suggestion=getattr(e, "suggestion", None),
            clickhouse_code=getattr(e, "clickhouse_code", None),
            clickhouse_error=getattr(e, "clickhouse_error", None),
        )
        for e in errors
    ]


def _save_blockers(result) -> list[SqlValidationError]:
    """Why a save of the checked rule is refused as invalid, empty when it is not.

    SQL that does not validate is refused on its SQL errors. SQL that validates
    can still leave nothing to run, such as a search with no filter, which the
    rule's own execution check reports.
    """
    sql_errors = _map_sql_errors(result.sql_errors or [])
    if not sql_errors:
        sql_errors = [SqlValidationError(message=m) for m in result.rule.validate_rule()]
    return sql_errors


def _refuse_uncompilable(result) -> None:
    """Refuse, before anything is written, a rule the hunt runner cannot compile.

    Raises:
        ProblemError: 422 ``rule_empty_filter`` when the SQL left no filter, with the time
            bounds taken out in ``dropped_bounds``. Else 422 ``invalid_sql``, every error in
            ``sql_errors``.
    """
    empty = empty_filter_refusal(result)
    if empty is not None:
        raise empty
    sql_errors = _save_blockers(result)
    if not sql_errors:
        return
    raise ProblemError(
        422,
        "Rule not saved: " + "; ".join(e.message for e in sql_errors),
        code=ErrorCode.INVALID_SQL,
        sql_errors=[e.model_dump(exclude_none=True) for e in sql_errors],
    )


def _refuse_matches_everything(result) -> None:
    """Refuse, before anything is written, a rule whose condition matches every event.

    Raises:
        ProblemError: 422 ``rule_matches_everything``, with the source and the
            detection WHERE in context.
    """
    if not result.matches_everything:
        return
    raise ProblemError(
        422,
        result.matches_everything,
        code=ErrorCode.RULE_MATCHES_EVERYTHING,
        source=source_label(result.rule),
        where_clause=result.rule.where_clause,
    )


def _rule_id_bases(text: str | None) -> tuple[str, ...]:
    """The slugs a rule name is made from for free text, the one a new rule takes first.

    A review branch's name drops a trailing dash, so no new id ends in one. Older engines
    kept the dash a long name was cut at, and their rules are still found under the second.
    """
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (text or "").strip()).strip("-").lower()
    cut = slug[:MAX_NAME_LENGTH]
    base = cut.rstrip("-") or "hyperdx-rule"
    return (base, cut) if cut and cut != base else (base,)


def _unique_rule_id(registry, saved_search_name: str | None, waiting: Iterable[str]) -> str:
    """Derive a rule id from the saved-search name that is not stored and not in *waiting*.

    The base is cut short to fit each ``-N`` suffix, so every candidate is a name a
    hunt can reference.
    """
    base = _rule_id_bases(saved_search_name)[0]
    candidates = (_numbered_rule_id(base, n) for n in itertools.count(1))
    taken = {name.casefold() for name in (*registry.names(), *waiting)}
    return next(name for name in candidates if name.casefold() not in taken)


def _numbered_rule_id(base: str, number: int) -> str:
    """The id the ``number``-th rule of one saved-search slug takes. The first is the slug."""
    suffix = f"-{number}" if number > 1 else ""
    return f"{base[: MAX_NAME_LENGTH - len(suffix)]}{suffix}"


def _id_number(name: str, bases: Sequence[str]) -> int | None:
    """Which rule of a saved search's *bases* an id names, or None when it names none."""
    key = name.casefold()
    suffix = _ID_NUMBER.search(key)
    number = int(suffix[1]) if suffix and key not in bases else 1
    return number if any(key == _numbered_rule_id(base, number) for base in bases) else None


def _build_create_response(result) -> RuleCreateResponse:
    sql_errors = _map_sql_errors(result.sql_errors or [])
    return RuleCreateResponse(
        rule=_rule_to_response(
            result.rule,
            sql_errors=sql_errors,
            volume_warnings=[*result.volume_warnings, *result.json_path_warnings],
        ),
        sanitize_summary=result.sanitize_summary or {},
        sql_errors=sql_errors,
        cost_estimate=result.cost_estimate,
    )
