# ruff: noqa: N999
"""Rules router -- a detection shared by hunts, written several ways.

GET    /api/v1/rules-v2              -> Paginated list (search)
POST   /api/v1/rules-v2              -> Create a rule
GET    /api/v1/rules-v2/{name}    -> Rule detail
GET    /api/v1/rules-v2/{name}/executions -> Finished fires of hunts that name the rule
PUT    /api/v1/rules-v2/{name}    -> Update rule
DELETE /api/v1/rules-v2/{name}    -> Delete rule
POST   /api/v1/rules-v2/run         -> Run a stored rule, or a detection that has not been saved
POST   /api/v1/rules-v2/validate     -> Validate SQL without creating
POST   /api/v1/rules-v2/preview      -> Compile a condition and check it as a save would, saving nothing

A rule names no source and no hunt. The hunt that runs it names the source table
and the rules it runs. Create and update take one detection: a ``where_clause``,
a ``cel_filter``, a full ``user_sql`` (what Search sends when it creates a rule),
or a ``match`` in the same shape as a source match. The stored rule keeps the
WHERE that detection compiles to.
"""

import functools
import re
import time
from dataclasses import replace
from typing import Annotated, Any, Literal

import sqlglot
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, BeforeValidator, Field, model_validator
from pydantic_core import to_jsonable_python
from scalo.api import (
    ListParams,
    ListQuery,
    Page,
    ProblemError,
    decode_page_token,
    encode_page_token,
    list_query,
    paginate,
    sort_by_order,
)
from scalo.concurrency import run_blocking
from scalo.expression import ExpressionError, TranspileError
from scalo.logger import logger
from sqlglot import exp
from sqlglot.errors import ParseError, SqlglotError

from dfe_engine.api.conventions import apply_search
from dfe_engine.api.deps import (
    CurrentUser,
    HuntConfigReg,
    OptionalHuntConfigReg,
    RuleReg,
    SchemaReg,
    Settings,
    SourceReg,
    allowed_at_system_or_own_org,
    get_clickhouse_client,
    held_tenant_ids,
    reads_every_org,
    require_action,
)
from dfe_engine.api.errors import ErrorCode, empty_filter_refusal
from dfe_engine.api.middleware.console_reads import read_under_budget
from dfe_engine.api.review import (
    apply_review_headers,
    review_audit_detail,
    set_review_headers,
)
from dfe_engine.api.v1.rule_creates import (
    repeat_warning,
    save_new_rule,
    save_search_rule,
)
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth import AuthorizationError
from dfe_engine.auth.audit import audit_permission_denied, audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.clickhouse.errors import caller_message
from dfe_engine.hunts.customers import hunt_tenant_ids
from dfe_engine.hunts.hunt_config_registry import HuntConfigNotFoundError, default_display_name
from dfe_engine.hunts.rule_condition import RuleCondition, RuleConditionError, compile_condition
from dfe_engine.hunts.rule_creation_service import CostEstimate, unknown_field_error
from dfe_engine.hunts.rule_guard import (
    match_everything,
    refuse_condition_escape,
    refuse_offbox_calls,
    source_label,
)
from dfe_engine.hunts.rule_model import Rule, RuleText, Severity, SeverityName
from dfe_engine.hunts.rule_model import RuleCreate as StoredRuleCreate
from dfe_engine.hunts.rule_registry import RuleNotFoundError
from dfe_engine.hunts.run_status import RuleExecutionRow, read_rule_executions
from dfe_engine.names import RuleName
from dfe_engine.settings import DFESettings

router = APIRouter(prefix="/rules-v2", tags=["Rules V2"], dependencies=[WRITE_TURN])

_REFUSED_RULE_RESPONSES: dict[int | str, dict] = {
    422: {
        "description": (
            "Refused, nothing written. The body failed validation (code validation_error): "
            "give a WHERE fragment, a CEL filter, a full user_sql query, or a match, "
            "one of them, and a WHERE fragment is not a full SQL statement. Or the "
            "detection was refused -- the WHERE fragment or the SQL does not parse, "
            "calls a function that reads outside the row (url, s3, a dictionary) or sends "
            "it to another service (the ai* functions), reads another table, the CEL "
            "filter does not transpile, or the match does not compile "
            "(code invalid_sql, the errors in sql_errors). "
            "Or the rule matches every event (code rule_matches_everything, the detection "
            "WHERE in context)."
        ),
    },
}

# A full statement is not a detection condition. The hunt supplies FROM.
# ``{{source}}`` is that same stand-in when a builder validates a full query.
_SOURCE_PLACEHOLDER = re.compile(r"(?i)\bFROM\s+\{\{\s*source\s*\}\}")
_STATEMENT = re.compile(
    r"(?is)^(select|with|insert|update|delete|create|drop|alter|truncate|grant|revoke|merge)\b"
)
_FORBIDDEN_KEYWORDS = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|MERGE)\b",
    re.IGNORECASE,
)
_WHERE_FIX = "Pass the condition only, for example severity = 'high'."


def _normalize_where(sql: str) -> str:
    """The detection condition, without a leading WHERE keyword."""
    return re.sub(r"(?is)^where\b", "", sql.strip()).strip()


_CEL_FIX = (
    "Check the expression's syntax and that it calls only functions the hunt profile "
    "allows. To divide two fields, wrap an operand in double() or int()."
)


def _empty_text(value: object) -> object:
    """Strip text, and treat a blank string as absent."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    return text or None


Description = Annotated[str | None, BeforeValidator(_empty_text)]
"""An optional string a blank value does not set."""


# -- Request/response models -----------------------------------


class _RuleWriteFields(RuleText):
    """Fields a create or update sets.

    One detection: a WHERE fragment, a CEL filter, a full ``user_sql`` query, or a
    ``match`` in the same shape as a source match.
    """

    model_config = {"extra": "forbid"}

    display_name: str | None = Field(
        default=None,
        description="Human-readable label (defaults from ``name`` when omitted on create)",
    )
    description: Description = Field(default=None, description="What the rule detects")
    severity: Severity = Field(default="medium", description="low|medium|high|critical")
    where_clause: Description = Field(
        default=None,
        min_length=1,
        description=(
            "Detection condition, the SQL after WHERE. The hunt that runs the rule names "
            "the table. Not a full SELECT. Give this or one other detection, not more"
        ),
    )
    cel_filter: Description = Field(
        default=None,
        min_length=1,
        description=(
            "CEL expression transpiled to the rule's WHERE. Give this or one other detection, not more"
        ),
    )
    user_sql: Description = Field(
        default=None,
        min_length=1,
        description=(
            "Full detection query: SELECT ... FROM <db>.<table> WHERE .... Search sends "
            "this when it creates a rule. The stored rule keeps the WHERE and drops the "
            "FROM, because the hunt names the table. Set ``source_type`` to 'hyperdx' "
            "for SQL a Search view renders. Give this or one other detection, not more"
        ),
    )
    source_type: Literal["raw", "hyperdx"] = Field(
        default="raw",
        description=(
            "'raw' for SQL written by hand, or 'hyperdx' for SQL a Search view renders. "
            "Applies to ``user_sql``"
        ),
    )
    match: RuleCondition | None = Field(
        default=None,
        description=(
            "Structured match, the same shape as a source match: one test of a field, "
            "or ``all`` or ``any`` of several, with ``negate``. The engine compiles it "
            "to the rule's WHERE and stores the match so a builder can reopen it. "
            "Give this or one other detection, not more"
        ),
    )

    @model_validator(mode="after")
    def _one_detection(self) -> _RuleWriteFields:
        given = [
            name
            for name in ("where_clause", "cel_filter", "user_sql", "match")
            if getattr(self, name) is not None
        ]
        if len(given) != 1:
            raise ValueError(
                "give 'where_clause', 'cel_filter', 'user_sql' or 'match', one of them"
            )
        if self.source_type != "raw" and self.user_sql is None:
            raise ValueError("source_type 'hyperdx' applies to a rule written as user_sql")
        if self.where_clause is not None and _STATEMENT.match(_normalize_where(self.where_clause)):
            raise ValueError("where_clause is the detection condition, not a full SQL statement")
        return self


class RuleV2CreateRequest(_RuleWriteFields):
    """Create a detection rule from one detection form."""

    name: RuleName = Field(description="Rule file name (YAML stem); must be unique")


class RuleV2UpdateRequest(_RuleWriteFields):
    """Replace a detection rule's label, description, severity, and detection."""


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


_DETECTIONS = ("where_clause", "cel_filter", "user_sql", "match")


def _given_detections(body: object) -> list[str]:
    """Which detection forms *body* carries."""
    return [name for name in _DETECTIONS if getattr(body, name, None) is not None]


class RuleV2RunRule(BaseModel):
    """The rule a run checks: a stored name, or one detection that has not been saved."""

    model_config = {"extra": "forbid"}

    name: Description = Field(
        default=None,
        description=(
            "Stored rule to run. Omit it and give one detection "
            "(where_clause, cel_filter, user_sql, or match) to run a rule that has not been saved"
        ),
    )
    where_clause: Description = Field(
        default=None,
        min_length=1,
        description=(
            "Detection condition to run, the SQL after WHERE. Give this or one other "
            "detection to run a rule that has not been saved"
        ),
    )
    cel_filter: Description = Field(
        default=None,
        min_length=1,
        description="CEL expression to run. Give this or one other detection, not more",
    )
    user_sql: Description = Field(
        default=None,
        min_length=1,
        description=(
            "Full detection query to run. The FROM is dropped, as on save, and the "
            "source in this request names the table. Give this or one other detection, not more"
        ),
    )
    source_type: Literal["raw", "hyperdx"] | None = Field(
        default=None,
        description="'raw' or 'hyperdx' when the detection is ``user_sql``. Ignored otherwise",
    )
    match: RuleCondition | None = Field(
        default=None,
        description=(
            "Structured match to run, the same shape as a source match. "
            "Give this or one other detection, not more"
        ),
    )

    @model_validator(mode="after")
    def _name_or_one_detection(self) -> RuleV2RunRule:
        given = _given_detections(self)
        if len(given) > 1:
            raise ValueError(
                "give 'where_clause', 'cel_filter', 'user_sql' or 'match', one of them"
            )
        if self.name and given:
            raise ValueError("give 'name' or one detection, not both")
        if not self.name and not given:
            raise ValueError(
                "give 'name', or one of 'where_clause', 'cel_filter', 'user_sql', 'match'"
            )
        if self.where_clause is not None and _STATEMENT.match(_normalize_where(self.where_clause)):
            raise ValueError("where_clause is the detection condition, not a full SQL statement")
        return self


class RuleV2RunRequest(BaseModel):
    """A source to run against, and the rule to check."""

    model_config = {"extra": "forbid"}

    source: str = Field(
        min_length=1,
        description="Source label whose rows the rule reads",
    )
    cost_window_minutes: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Lookback window in minutes the volume estimate and the run both use. "
            "Absent or 0 uses the deployment's preview window."
        ),
    )
    rule: RuleV2RunRule = Field(
        description="Stored rule name, or the detection to run without saving it",
    )


class RuleV2RunResponse(BaseModel):
    """One on-demand run. Nothing is written, and an unsaved detection is not stored."""

    source: str = Field(description="Source label the run read")
    source_db: str = Field(description="Database the run read")
    source_table: str = Field(description="Table the run read")
    cost_window_minutes: int = Field(
        description="Lookback window, in minutes, the estimate and the run both used"
    )
    cost_estimate: CostEstimate = Field(
        description="Alert-volume estimate over that window on the source's rows"
    )
    sql_errors: list[SqlValidationError] = Field(
        default_factory=list,
        description=(
            "Why the rule was not run, or the ClickHouse error when the SELECT failed. "
            "Empty when the run finished"
        ),
    )
    columns: list[str] = Field(
        default_factory=list,
        description="Column names in each result row. Empty when the run did not finish",
    )
    results: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Matching rows in the window, each a column name to value. At most the "
            "deployment's detections-per-run cap. Empty when nothing matched or the run failed"
        ),
    )
    execution_time_ms: float = Field(
        description="How long the SELECT of matching rows took, in milliseconds. Zero when it was not run"
    )
    truncated: bool = Field(
        default=False,
        description=(
            "True when the SELECT stopped at the detections-per-run cap, so more rows "
            "matched than were returned"
        ),
    )


class RuleV2Response(BaseModel):
    """A detection rule as the API returns it.

    ``where_clause`` is the condition a hunt runs. For a CEL rule it is the
    filter transpiled to SQL, and ``cel_filter`` is the expression the author wrote.
    """

    name: str = Field(description="Rule file name (YAML stem)")
    display_name: str = Field(description="Human-readable rule label")
    description: Description = Field(default=None, description="What the rule detects")
    severity: str
    where_clause: str = Field(description="Detection condition a hunt runs against its own source")
    cel_filter: str | None = Field(
        default=None,
        description="CEL expression the WHERE was transpiled from, absent when the rule is a WHERE fragment",
    )
    match: RuleCondition | None = Field(
        default=None,
        description=(
            "The structured match the WHERE was compiled from, in the same shape as a "
            "source match. Absent when the rule was written as SQL, a WHERE fragment, or CEL"
        ),
    )
    source_type: Literal["raw", "hyperdx"] | None = Field(
        default=None,
        description=(
            "How the rule's SQL was written: raw, or hyperdx for SQL a Search view renders. "
            "Absent when the rule is a WHERE fragment, a CEL filter, or a match"
        ),
    )
    original_sql: str = Field(
        default="",
        description=(
            "The SQL the rule was written as. Empty when the rule is a WHERE fragment, "
            "a CEL filter, or a match"
        ),
    )
    associated_hunt_count: int = Field(
        default=0,
        ge=0,
        description="Hunts whose rules include this rule",
    )
    warnings: list[str] = Field(default_factory=list)
    sql_errors: list[SqlValidationError] = Field(default_factory=list)
    created_at: str


class RuleV2Summary(BaseModel):
    """A detection rule in a listing."""

    name: str = Field(description="Rule file name (YAML stem)")
    display_name: str
    description: Description = Field(default=None, description="What the rule detects")
    severity: str
    created_at: str
    associated_hunt_count: int = Field(
        default=0,
        ge=0,
        description="Hunts whose rules include this rule",
    )


class RuleV2CreateResponse(BaseModel):
    """The created rule and any validation notes. Nothing here names a hunt or a source."""

    rule: RuleV2Response
    sanitize_summary: dict = Field(default_factory=dict)
    sql_errors: list[SqlValidationError] = Field(default_factory=list)


class RuleV2FromHyperdxRequest(RuleText):
    """Create a hunt rule from the SQL a Search view runs.

    Search renders the view to ``raw_sql`` (or ``user_sql``, the name the rule
    pipeline uses) and sends it here. The create pipeline strips the UI meta
    (time bounds, LIMIT, ``__hdx_time_bucket``, SETTINGS) via the dfe-hyperdx
    sanitizer, and the engine derives a unique rule id from the saved-search
    name. The caller gets that id back and opens ``/rules-v2/{id}`` -- no id to
    invent, no IndexedDB round-trip.
    """

    model_config = {"extra": "forbid"}

    raw_sql: Description = Field(
        default=None,
        min_length=1,
        description="The ClickHouse SELECT the Search view renders to. Give this or ``user_sql``",
    )
    user_sql: Description = Field(
        default=None,
        min_length=1,
        description=(
            "The same SELECT, under the name the rule pipeline uses. Give this or ``raw_sql``"
        ),
    )
    saved_search_name: str | None = Field(
        default=None, description="Search saved-search name; seeds the rule id and label"
    )
    severity: Severity = Field(default="medium", description="low|medium|high|critical")
    description: Description = Field(default=None, description="What the rule detects")

    @model_validator(mode="after")
    def _one_query(self) -> RuleV2FromHyperdxRequest:
        if (self.raw_sql is None) == (self.user_sql is None):
            raise ValueError("give 'raw_sql' or 'user_sql', one of the two")
        return self

    @property
    def sql(self) -> str:
        """The SELECT Search sent, under whichever name it used."""
        return self.user_sql or self.raw_sql or ""


class RuleV2FromHyperdxResponse(BaseModel):
    """The rule created from a Search query."""

    id: str = Field(description="Created rule id (YAML stem); open at /rules-v2/{id}")
    display_name: str
    sanitize_summary: dict = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    sql_errors: list[SqlValidationError] = Field(default_factory=list)


class RuleExecution(BaseModel):
    """One finished fire of a hunt that names this rule. The rows it wrote are not included."""

    execution_id: str = Field(
        description="This fire's id: the hunt name and the scheduled fire, as {hunt}:{fire}"
    )
    hunt_name: str = Field(description="Hunt whose fire this is")
    fire: int = Field(description="Epoch seconds of the scheduled fire")
    status: str = Field(description="completed, or failed when the fire raised")
    rows_returned: int = Field(description="Rows the fire wrote. A failed fire is 0")
    error: str | None = Field(
        default=None,
        description="Why the fire failed, or which rules a completed fire ran without. Absent otherwise",
    )
    execution_time_ms: float = Field(description="How long the fire took, in milliseconds")
    cost_window_minutes: int = Field(
        description="Lookback the alert-volume estimate counted over, 0 when it was not measured"
    )
    cost_estimate: CostEstimate


# -- Endpoints ------------------------------------------------


_SEARCH_FIELDS = ("name", "display_name", "description", "severity")


RulesList = Annotated[
    ListQuery,
    Depends(
        list_query(
            order_by=("name", "display_name", "description", "severity", "created_at"),
            tiebreak="name",
            search=_SEARCH_FIELDS,
        )
    ),
]


@router.get(
    "",
    response_model=Page[RuleV2Summary],
    dependencies=[Depends(require_action(scopes_dict["rule_read"]))],
)
def list_rules(
    user: CurrentUser,
    registry: RuleReg,
    hunts: OptionalHuntConfigReg,
    query: RulesList,
    severity: SeverityName | None = Query(None, description="Filter by severity"),
):
    """List detection rules with pagination and search.

    Each rule carries ``associated_hunt_count``, how many hunts name it.
    """
    raw = registry.list_rules()
    hunt_counts = _associated_hunt_counts(hunts)

    if severity is not None:
        sev = severity.lower()
        raw = [row for row in raw if row.get("severity", "").lower() == sev]

    # A missing description is empty for search, and the summary shows it as absent.
    for row in raw:
        row["description"] = row.get("description") or ""
        row["associated_hunt_count"] = hunt_counts.get(row.get("name") or "", 0)

    raw = apply_search(raw, query.search, _SEARCH_FIELDS)
    raw = sort_by_order(raw, query.order_by)

    summaries = [RuleV2Summary.model_validate(row) for row in raw]
    return paginate(summaries, query, bound={"severity": severity})


@router.post(
    "",
    response_model=RuleV2CreateResponse,
    status_code=201,
    responses=_REFUSED_RULE_RESPONSES,
    dependencies=[Depends(require_action(scopes_dict["rule_write"]))],
)
def create_rule(
    body: RuleV2CreateRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    request: Request,
    hunts: OptionalHuntConfigReg,
    response: Response,
):
    """Create a detection rule from one detection form.

    The rule stores that detection and nothing about a source or a hunt. A hunt
    names the rules it runs and the table they read. A full ``user_sql`` query
    is reduced to its WHERE, and a ``match`` is compiled to one. A filter that
    does not transpile, or a detection the hunt runner would refuse, is 422 and
    nothing is written.

    A production+team write is routed to a review branch instead of the branch the
    runner git-syncs, and the ``X-DFE-Review-Required`` header says so.
    """
    if registry.name_exists(body.name):
        raise ProblemError(409, f"Rule '{body.name}' already exists", code="conflict")

    display = (
        body.display_name if body.display_name is not None else default_display_name(body.name)
    )
    rule, sql_errors = _rule_from_write(
        settings,
        body,
        rule_id=body.name,
        display_name=display,
        description=body.description,
        tenant_ids=held_tenant_ids(request, user, scopes_dict["rule_write"]),
    )
    _refuse_detection(rule, sql_errors)
    outcome = save_new_rule(registry, rule, request=request, user=user)
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "rule", body.name, "created", review_audit_detail(outcome))
    return _build_create_response(rule, sql_errors, hunts=hunts)


@router.post(
    "/from-hyperdx",
    summary="Create Rule From Search",
    response_model=RuleV2FromHyperdxResponse,
    status_code=201,
    responses=_REFUSED_RULE_RESPONSES,
    dependencies=[Depends(require_action(scopes_dict["rule_write"]))],
)
async def create_rule_from_hyperdx(
    body: RuleV2FromHyperdxRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
):
    """Create a rule from the SQL a Search view renders to.

    The pipeline keeps the detection WHERE and drops the query's FROM, so the
    stored rule names no source and no hunt. A view that does not compile, or
    that matches every event, is refused with 422. RBAC: ``rule:write``
    (data_analyst) -- ``org_viewer`` has neither this grant nor the UI button.

    A create sent again returns the rule the first one made, on main or in review,
    with a warning that says so. No second rule is written.
    """
    return await run_blocking(
        functools.partial(
            _create_rule_from_sql, body, user, settings, registry, request, response, hunts
        )
    )


def _create_rule_from_sql(
    body: RuleV2FromHyperdxRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    request: Request,
    response: Response,
    hunts: OptionalHuntConfigReg,
) -> RuleV2FromHyperdxResponse:
    """The deploy-repo and ClickHouse half of ``create_rule_from_hyperdx``, on a worker thread."""
    from dfe_engine.hunts.rule_creation_service import RuleCreateRequest as SvcRequest

    service = _rule_service(settings)
    reading = service.read_request(
        SvcRequest(
            name=body.saved_search_name or "",
            severity=body.severity,
            source_type="hyperdx",
            user_sql=_with_source_table(body.sql, settings),
        )
    )
    plan = _SOURCE_PLACEHOLDER.search(body.sql) is None
    results: list[Any] = []

    def check(rule_id: str) -> Rule:
        named = {"name": body.saved_search_name or default_display_name(rule_id)}
        named_reading = replace(reading, request=reading.request.model_copy(update=named))
        fence = _preview_tenant_ids(request, user, hunts, rule_id, None)
        result = service.check_reading(named_reading, rule_id, tenant_ids=fence, plan=plan)
        _refuse_uncompilable(result)
        _refuse_matches_everything(result)
        results.append(result)
        # Search SQL names a table. The rule keeps the WHERE; the hunt names the source.
        return _without_hunt_or_source(result.rule, description=body.description).model_copy(
            update={"source_type": "hyperdx", "original_sql": body.sql}
        )

    def repeats(rule: Rule) -> bool:
        return (
            rule.where_clause == reading.parsed.where_clause
            and rule.severity == body.severity
            and (rule.description or "").strip() == (body.description or "").strip()
            and not (rule.source_table or rule.source or rule.hunt_name or rule.cel_filter)
        )

    saved = save_search_rule(
        body.saved_search_name,
        repeats,
        reading.parsed.where_clause,
        check,
        registry=registry,
        hunts=hunts,
        request=request,
        user=user,
    )
    if saved.repeated:
        checked = service.check_reading(reading, saved.rule.rule_id, ask_clickhouse=False)
        _refuse_uncompilable(checked)
        _refuse_matches_everything(checked)
        set_review_headers(response, review_required=saved.branch is not None, pr_url=saved.pr_url)
        return RuleV2FromHyperdxResponse(
            id=saved.rule.rule_id,
            display_name=saved.rule.name,
            sanitize_summary=reading.sanitize_summary,
            warnings=[*saved.rule.warnings, repeat_warning(saved.branch)],
        )
    apply_review_headers(response, saved.outcome)
    result = results[-1]
    return RuleV2FromHyperdxResponse(
        id=saved.rule.rule_id,
        display_name=result.rule.name,
        sanitize_summary=result.sanitize_summary or {},
        warnings=[*result.rule.warnings, *result.volume_warnings],
        sql_errors=_map_sql_errors(result.sql_errors or []),
    )


@router.post(
    "/validate",
    response_model=SqlValidationResponse,
    dependencies=[
        Depends(require_action(scopes_dict["rule_validate"])),
        Depends(read_under_budget),
    ],
)
def validate_rule_sql(
    body: SqlValidationRequest,
    user: CurrentUser,
    settings: Settings,
    request: Request,
):
    """Validate a detection query (SELECT ... FROM ...) without creating a rule.

    ``FROM {{source}}`` stands in for the table the hunt names. The check fills
    it with the deployment's data database and landing table so the statement
    parses, and does not plan that stand-in table: its columns are not the
    source's. A named table is planned, and the response lists any syntax errors
    or validation issues.
    """
    service = _rule_service(settings)
    errors = service.validate_sql(
        _with_source_table(body.sql, settings),
        plan=_SOURCE_PLACEHOLDER.search(body.sql) is None,
        tenant_ids=held_tenant_ids(request, user, scopes_dict["rule_validate"]),
    )

    return SqlValidationResponse(valid=len(errors) == 0, errors=_map_sql_errors(errors))


@router.post(
    "/preview",
    response_model=RulePreviewResponse,
    dependencies=[
        Depends(require_action(scopes_dict["rule_validate"])),
        Depends(read_under_budget),
    ],
)
def preview_rule(
    body: RulePreviewRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    request: Request,
    hunts: OptionalHuntConfigReg,
) -> RulePreviewResponse:
    """Compile a condition and check it exactly as a save would, writing nothing.

    Runs the creation pipeline of ``POST /rules-v2`` (compile, parse, the forbidden-keyword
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
    result = _rule_service(settings).create_rule(svc_request, rule_id, tenant_ids=fence)
    return RulePreviewResponse(
        user_sql=result.rule.original_sql,
        source_db=result.rule.source_db,
        source_table=result.rule.source_table,
        where_clause=result.rule.where_clause,
        sql_errors=_save_blockers(result),
        matches_everything=result.matches_everything,
        cost_estimate=result.cost_estimate,
    )


def _row_read_tenant_ids(request: Request, user: CurrentUser) -> list[str] | None:
    """The tenant ids a rule run may return rows from, or None for every org.

    Raises:
        AuthorizationError: The caller holds no ``schema:read``, so it may not see rows.
    """
    rows = scopes_dict["schema_read"]
    if not allowed_at_system_or_own_org(request, user, rows):
        reason = f"a rule run returns source rows, which needs '{rows}'"
        audit_permission_denied(user.user_id, rows, user.roles, reason)
        raise AuthorizationError(f"Action '{rows}' denied: {reason}")
    validate = held_tenant_ids(request, user, scopes_dict["rule_validate"])
    read = held_tenant_ids(request, user, rows)
    if validate is None:
        return read
    if read is None:
        return validate
    return sorted(set(validate) & set(read))


@router.post(
    "/run",
    response_model=RuleV2RunResponse,
    dependencies=[
        Depends(require_action(scopes_dict["rule_validate"])),
        Depends(read_under_budget),
    ],
)
def run_rule_draft(
    body: RuleV2RunRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    sources: SourceReg,
    schemas: SchemaReg,
    request: Request,
) -> RuleV2RunResponse:
    """Run a stored rule, or a detection that has not been saved, writing nothing.

    Give ``rule.name`` to run a stored rule, or one of ``rule.where_clause``,
    ``rule.cel_filter``, ``rule.user_sql``, or ``rule.match`` to run that detection
    without creating a rule.
    The source is read the way a sample of it is read: its own table when that
    version is deployed, otherwise the landing table filtered to the source's
    match. The volume estimate and the SELECT of matching rows share the lookback
    window, and both are held to the orgs the caller may read. A detection the
    hunt runner would refuse, or a SELECT ClickHouse rejects, comes back with
    200 and the reason in ``sql_errors``.

    The run returns source rows, so it also needs ``schema:read``, as sample-rows
    does, and reads only the orgs both grants reach. 403 without it.
    """
    return _run_rule_request(
        body=body,
        tenant_ids=_row_read_tenant_ids(request, user),
        settings=settings,
        registry=registry,
        sources=sources,
        schemas=schemas,
    )


@router.get(
    "/{name}/executions",
    response_model=Page[RuleExecution],
    dependencies=[Depends(require_action(scopes_dict["rule_read"]))],
)
def list_rule_executions(
    name: str,
    registry: RuleReg,
    hunts: HuntConfigReg,
    query: ListParams,
    settings: Settings,
    user: CurrentUser,
    request: Request,
) -> Page[RuleExecution]:
    """List the finished fires of the hunts that name this rule, newest first.

    Each item is one fire of one such hunt, named ``{hunt}:{fire}``: how many rows
    the fire wrote, the error when it failed, how long it took, and the alert-volume
    estimate over its cost window. A fire runs every rule in its hunt together, so
    those figures are the fire's, and the rows themselves are not returned. A
    run-now that is still queued is not a fire yet. A rule no hunt names has an
    empty list, and so has a caller who may not list a hunt's own executions.

    503 is reserved for ClickHouse actually being unreachable.
    """
    try:
        registry.get(name)
    except RuleNotFoundError:
        raise ProblemError(404, f"Rule '{name}' not found", code="not_found") from None

    shown = not settings.auth.enabled or reads_every_org(request, user, scopes_dict["hunt_read"])
    hunt_ids = sorted(hunts.hunt_names_referencing_rule(name)) if shown else []
    start = decode_page_token(query) + query.skip
    if not hunt_ids:
        return Page[RuleExecution](items=[], next_page_token=None, total_size=0)

    try:
        client, db = _data_database_client(settings)
        rows, total = read_rule_executions(
            client, db, hunt_ids, limit=query.page_size, offset=start
        )
    except Exception as exc:
        if not _clickhouse_unreachable(exc):
            logger.exception("could not list rule executions", rule=name, error=str(exc))
            raise ProblemError(
                500,
                "The executions could not be listed and the cause was not a ClickHouse "
                "connection failure; the error is in the engine log",
                code="executions_unavailable",
            ) from exc
        logger.error("could not list rule executions", rule=name, error=str(exc))
        raise ProblemError(
            503,
            "The hunt coordination tables in ClickHouse are unreachable, so the "
            "executions could not be listed.",
            code="clickhouse_unreachable",
        ) from exc

    end = start + query.page_size
    next_token = encode_page_token(end, query) if end < total else None
    return Page[RuleExecution](
        items=[_rule_execution(row) for row in rows],
        next_page_token=next_token,
        total_size=total,
    )


@router.get(
    "/{name}",
    response_model=RuleV2Response,
    dependencies=[Depends(require_action(scopes_dict["rule_read"]))],
)
def get_rule(
    name: str,
    user: CurrentUser,
    registry: RuleReg,
    settings: Settings,
    hunts: OptionalHuntConfigReg,
):
    """Get a detection rule by file name.

    ``associated_hunt_count`` is how many hunts name this rule.
    """
    try:
        rule = registry.get(name)
    except RuleNotFoundError:
        raise ProblemError(404, f"Rule '{name}' not found", code="not_found") from None
    sql_errors = _where_errors(settings, rule.where_clause)
    return _rule_to_response(
        rule,
        sql_errors=sql_errors,
        associated_hunt_count=_associated_hunt_counts(hunts).get(name, 0),
    )


@router.put(
    "/{name}",
    response_model=RuleV2CreateResponse,
    responses=_REFUSED_RULE_RESPONSES,
    dependencies=[Depends(require_action(scopes_dict["rule_write"]))],
)
def update_rule(
    name: str,
    body: RuleV2UpdateRequest,
    user: CurrentUser,
    settings: Settings,
    registry: RuleReg,
    hunts: OptionalHuntConfigReg,
    request: Request,
    response: Response,
):
    """Replace a detection rule's label, description, severity, and detection.

    The replacement is one detection form, as on create. It does not record a
    source or a hunt. A replacement the hunt runner would refuse is 422 and the
    stored rule is left as it was.

    A production+team write is routed to a review branch instead of the branch the
    runner git-syncs, and the ``X-DFE-Review-Required`` header says so.
    """
    try:
        existing = registry.get(name)
    except RuleNotFoundError:
        raise ProblemError(404, f"Rule '{name}' not found", code="not_found") from None

    display = body.display_name if body.display_name is not None else existing.name
    # Omitted keeps the stored description. An empty string clears it.
    if "description" in body.model_fields_set:
        description = body.description
    else:
        description = existing.description
    rule, sql_errors = _rule_from_write(
        settings,
        body,
        rule_id=name,
        display_name=display,
        description=description,
        tenant_ids=held_tenant_ids(request, user, scopes_dict["rule_write"]),
    )
    _refuse_detection(rule, sql_errors)
    updated = rule.model_copy(update={"created_at": existing.created_at})
    outcome = registry.save(updated, created_by=user.user_id)
    apply_review_headers(response, outcome)
    audit_resource_change(user.user_id, "rule", name, "updated", review_audit_detail(outcome))
    return _build_create_response(updated, sql_errors, hunts=hunts)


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


def _with_source_table(sql: str, settings: Settings) -> str:
    """``sql`` with ``FROM {{source}}`` replaced by a table the check can read.

    A v2 rule names no source. The placeholder lets a builder validate the query
    anyway, and the replacement is only for this check.
    """
    from dfe_engine.clickhouse.quoting import quote_identifier
    from dfe_engine.source.models import DEFAULT_LANDING_LABEL

    clickhouse = getattr(settings, "clickhouse", None)
    database = getattr(clickhouse, "effective_data_database", None) or "dfe"
    target = f"{quote_identifier(database)}.{quote_identifier(DEFAULT_LANDING_LABEL)}"
    return _SOURCE_PLACEHOLDER.sub(lambda _match: f"FROM {target}", sql)


def _rule_service(settings: Settings):
    """The creation service every rule check and save runs through."""
    from dfe_engine.hunts.org_fence import rule_client
    from dfe_engine.hunts.rule_creation_service import RuleCreationService
    from dfe_engine.settings import HuntsSettings, get_clickhouse_config

    clickhouse = getattr(settings, "clickhouse", None)
    hunts = settings.hunts
    if not isinstance(hunts, HuntsSettings):
        hunts = HuntsSettings(lookup_databases=list(getattr(hunts, "lookup_databases", []) or []))
    return RuleCreationService(
        ch_config=get_clickhouse_config(settings) if clickhouse is not None else None,
        rule_client=functools.partial(rule_client, settings) if clickhouse is not None else None,
        hunts=hunts,
        data_database=getattr(clickhouse, "effective_data_database", None),
    )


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
    running = set(hunts.hunt_names_referencing_rule(rule)) if hunts is not None else set()
    if hunt_name:
        running.add(hunt_name)
    hunt_ids: set[str] | None = None
    for hunt in sorted(running):
        try:
            definition = hunts.get(hunt) if hunts is not None else None
        except HuntConfigNotFoundError:
            continue
        if definition is not None:
            hunt_ids = (hunt_ids or set()) | set(hunt_tenant_ids(definition)[0])
    if hunt_ids is None:
        return readable
    if readable is None:
        return sorted(hunt_ids)
    return sorted(hunt_ids & set(readable))


def _associated_hunt_counts(hunts: Any) -> dict[str, int]:
    """How many hunts name each rule. A hunt that repeats a rule counts once."""
    counts: dict[str, int] = {}
    if hunts is None:
        return counts
    for hunt in hunts.list_hunts():
        named = {name for name in hunt.get("rules") or [] if isinstance(name, str) and name}
        for name in named:
            counts[name] = counts.get(name, 0) + 1
    return counts


def _rule_to_response(
    rule,
    *,
    sql_errors: list[SqlValidationError] | None = None,
    associated_hunt_count: int = 0,
) -> RuleV2Response:
    """A rule as the API returns it: the detection, and how many hunts name it."""
    return RuleV2Response(
        name=rule.rule_id,
        display_name=rule.name,
        description=rule.description,
        severity=rule.severity,
        where_clause=rule.where_clause,
        cel_filter=rule.cel_filter,
        match=rule.condition,
        source_type=rule.source_type,
        original_sql=rule.original_sql,
        associated_hunt_count=associated_hunt_count,
        warnings=list(rule.warnings),
        sql_errors=sql_errors or [],
        created_at=rule.created_at,
    )


def _without_hunt_or_source(rule: Rule, *, description: str | None) -> Rule:
    """A copy that keeps the detection and drops source and hunt.

    The copy also drops the query the parser saw. A rule written as SQL puts the
    author's text back, because that text is what detail returns.
    """
    return rule.model_copy(
        update={
            "description": description,
            "source_db": None,
            "source_table": None,
            "source": None,
            "hunt_name": None,
            "original_sql": "",
            "condition": None,
            "had_select_star": False,
        }
    )


def _rule_from_user_sql(
    settings: Settings,
    body: _RuleWriteFields,
    *,
    rule_id: str,
    display_name: str,
    description: str | None,
    tenant_ids: list[str] | None,
) -> tuple[Rule, list[SqlValidationError]]:
    """The WHERE a full query reduces to. The hunt names the table, so the FROM is dropped.

    ``FROM {{source}}`` is filled the same way ``POST /rules-v2/validate`` fills it,
    so a query that validated can be saved. ``source_type`` 'hyperdx' then runs the
    Search sanitizer, which is how a view's rendered SQL becomes a rule.
    """
    from dfe_engine.hunts.rule_creation_service import RuleCreateRequest as SvcRequest

    result = _rule_service(settings).create_rule(
        SvcRequest(
            name=display_name,
            severity=body.severity,
            source_type=body.source_type,
            user_sql=_with_source_table(body.user_sql or "", settings),
            estimate_cost=False,
        ),
        rule_id,
        tenant_ids=tenant_ids,
        plan=_SOURCE_PLACEHOLDER.search(body.user_sql or "") is None,
    )
    stored = _without_hunt_or_source(result.rule, description=description).model_copy(
        update={"source_type": body.source_type, "original_sql": body.user_sql or ""}
    )
    errors = _map_sql_errors(result.sql_errors or [])
    if not errors:
        errors = _where_errors(settings, stored.where_clause)
    return stored, errors


def _rule_from_match(
    settings: Settings,
    match: RuleCondition,
    *,
    rule_id: str,
    display_name: str,
    description: str | None,
    severity: str,
) -> tuple[Rule, list[SqlValidationError]]:
    """The WHERE a structured match compiles to, stored beside the match.

    A field is read the way a source match reads one: a name starting with ``_``
    is a column, and any other name is a path inside the record.
    """
    try:
        where = compile_condition(match)
    except RuleConditionError as exc:
        rule = Rule(
            rule_id=rule_id,
            name=display_name,
            description=description,
            severity=severity,
            condition=match,
        )
        return rule, [SqlValidationError(message=str(exc))]
    rule = Rule(
        rule_id=rule_id,
        name=display_name,
        description=description,
        severity=severity,
        where_clause=where,
        condition=match,
    )
    return rule, _where_errors(settings, where)


def _rule_from_write(
    settings: Settings,
    body: _RuleWriteFields,
    *,
    rule_id: str,
    display_name: str,
    description: str | None,
    tenant_ids: list[str] | None,
) -> tuple[Rule, list[SqlValidationError]]:
    """The rule a create or update would store, and why it would be refused.

    ``tenant_ids`` are the orgs its author may read, or None for every org.
    """
    if body.cel_filter is not None:
        try:
            rule = Rule.from_create(
                StoredRuleCreate(
                    name=display_name,
                    severity=body.severity,
                    cel_filter=body.cel_filter,
                ),
                rule_id=rule_id,
            )
        except (ExpressionError, TranspileError) as exc:
            rule = Rule(
                rule_id=rule_id,
                name=display_name,
                severity=body.severity,
                cel_filter=body.cel_filter,
            )
            return _without_hunt_or_source(rule, description=description), [
                SqlValidationError(message=f"CEL filter refused: {exc}", suggestion=_CEL_FIX)
            ]
        errors = _where_errors(settings, rule.where_clause)
        return _without_hunt_or_source(rule, description=description), errors

    if body.user_sql is not None:
        return _rule_from_user_sql(
            settings,
            body,
            rule_id=rule_id,
            display_name=display_name,
            description=description,
            tenant_ids=tenant_ids,
        )

    if body.match is not None:
        return _rule_from_match(
            settings,
            body.match,
            rule_id=rule_id,
            display_name=display_name,
            description=description,
            severity=body.severity,
        )

    where = _normalize_where(body.where_clause or "")
    errors = _where_errors(settings, where)
    rule = Rule(
        rule_id=rule_id,
        name=display_name,
        description=description,
        severity=body.severity,
        where_clause=where,
    )
    return rule, errors


def _where_errors(settings: Settings, where: str) -> list[SqlValidationError]:
    """Why a WHERE fragment cannot be saved, empty when a hunt can run it."""
    text = where.strip()
    if not text:
        return [
            SqlValidationError(
                message="Rule has empty detection logic (WHERE clause).",
                suggestion=_WHERE_FIX,
            )
        ]
    if _STATEMENT.match(text):
        return [
            SqlValidationError(
                message="A rule takes a WHERE fragment or a CEL filter, not a full SQL statement.",
                suggestion=_WHERE_FIX,
            )
        ]
    try:
        parsed = sqlglot.parse_one(text, read="clickhouse")
    except (ParseError, SqlglotError) as exc:
        return [
            SqlValidationError(
                message=f"WHERE clause does not parse as ClickHouse: {exc}",
                suggestion=_WHERE_FIX,
            )
        ]
    if isinstance(parsed, exp.Query):
        return [
            SqlValidationError(
                message="A rule takes a WHERE fragment or a CEL filter, not a full SQL statement.",
                suggestion=_WHERE_FIX,
            )
        ]

    from dfe_engine.hunts.rule_creation_service import _mask_quoted

    errors: list[SqlValidationError] = []
    keyword = _FORBIDDEN_KEYWORDS.search(_mask_quoted(text))
    if keyword is not None:
        errors.append(
            SqlValidationError(
                message=f"WHERE contains forbidden keyword '{keyword.group(0).upper()}'.",
                position=keyword.start(),
                suggestion="A detection condition cannot change data.",
            )
        )
    offbox = refuse_offbox_calls(text)
    if offbox is not None:
        errors.append(
            SqlValidationError(
                message=offbox,
                suggestion=(
                    "A rule matches rows of the hunt's source table; take the call out of "
                    "the condition."
                ),
            )
        )
    escape = refuse_condition_escape(text, lookup_databases=settings.hunts.lookup_databases)
    if escape is not None:
        errors.append(
            SqlValidationError(
                message=escape,
                suggestion=(
                    "A rule matches rows of the hunt's source table; compare against a list of "
                    "values, not another table."
                ),
            )
        )
    return errors


def _cost_window(service, minutes: int | None) -> int:
    """The lookback the volume estimate and the on-demand run both count over."""
    window = service._hunts.detection_guard.preview_window_minutes
    if minutes is not None and minutes > 0:
        return minutes
    return window


def _unmeasured_cost(window: int, reason: str) -> CostEstimate:
    """An estimate that was not counted, carrying why."""
    return CostEstimate(window_minutes=window, warnings=[reason])


def _match_sql(match_rule, source_name: str) -> str:
    """The landing-table filter for a source match, empty when the source owns its table.

    Raises:
        ProblemError: 422 when the match is a group or a negation no one-field filter holds.
    """
    from dfe_engine.api.v1.schemas import _match_query_kwargs
    from dfe_engine.clickhouse.quoting import quote_literal
    from dfe_engine.services.schema.json_promotion_service import match_condition

    match = _match_query_kwargs(match_rule, source_name)
    sql, params = match_condition(
        match["match_field"],
        match["match_value"],
        match_operator=match["match_operator"],
    )
    value = params.get("match_value")
    if value is not None:
        sql = sql.replace("{match_value:String}", quote_literal(str(value)))
    return sql


def _source_read(source_name, sources, schemas, settings, client):
    """The database, table, and match filter a source's rows are read through.

    Raises:
        ProblemError: 404 when the source is not registered, 422 when its match
            cannot be expressed as a filter on the landing table.
    """
    from dfe_engine.api.v1.schemas import _discovery_target
    from dfe_engine.services.schema.json_promotion_service import JsonPromotionError
    from dfe_engine.source.registry import SourceNotFoundError

    try:
        source = sources.get_source(source_name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source '{source_name}' not found", code="not_found") from None
    clickhouse = getattr(settings, "clickhouse", None)
    database = getattr(clickhouse, "effective_data_database", None) or "dfe"
    version_id = source.runtime_version_id()
    version = source.version(version_id)
    table, match_rule, _columns = _discovery_target(
        source, version, schemas, version_id=version_id, ch=client, db=database
    )
    try:
        extra = _match_sql(match_rule, source.source)
    except JsonPromotionError as exc:
        raise ProblemError(
            422, f"Source '{source_name}' cannot be filtered: {exc}", code="match_not_sampleable"
        ) from exc
    return database, table, extra


def _draft_rule(
    settings: Settings, spec: RuleV2RunRule, tenant_ids: list[str] | None
) -> tuple[Rule, list[SqlValidationError]]:
    """The rule *spec* would store, without storing it."""
    write = _RuleWriteFields(
        where_clause=spec.where_clause,
        cel_filter=spec.cel_filter,
        user_sql=spec.user_sql,
        source_type=(spec.source_type or "raw") if spec.user_sql else "raw",
        match=spec.match,
    )
    return _rule_from_write(
        settings,
        write,
        rule_id="draft",
        display_name="draft",
        description=None,
        tenant_ids=tenant_ids,
    )


def _run_rule_request(
    *,
    body: RuleV2RunRequest,
    tenant_ids: list[str] | None,
    settings: Settings,
    registry,
    sources,
    schemas,
) -> RuleV2RunResponse:
    """Run the detection in ``body.rule``, or the stored rule it names. Writes nothing."""
    spec = body.rule
    if _given_detections(spec):
        rule, errors = _draft_rule(settings, spec, tenant_ids)
        return _run_stored_rule(
            name=spec.name or "draft",
            source_name=body.source,
            cost_window_minutes=body.cost_window_minutes,
            tenant_ids=tenant_ids,
            settings=settings,
            registry=registry,
            sources=sources,
            schemas=schemas,
            rule=rule,
            compile_errors=errors,
        )
    if not spec.name:
        raise ProblemError(
            422,
            "give 'name', or one of 'where_clause', 'cel_filter', 'user_sql', 'match'",
            code="detection_required",
        )
    return _run_stored_rule(
        name=spec.name,
        source_name=body.source,
        cost_window_minutes=body.cost_window_minutes,
        tenant_ids=tenant_ids,
        settings=settings,
        registry=registry,
        sources=sources,
        schemas=schemas,
    )


def _run_stored_rule(
    *,
    name: str,
    source_name: str,
    cost_window_minutes: int | None,
    tenant_ids: list[str] | None,
    settings: Settings,
    registry,
    sources,
    schemas,
    rule: Rule | None = None,
    compile_errors: list[SqlValidationError] | None = None,
) -> RuleV2RunResponse:
    """Estimate and run one rule against a source. Writes nothing."""
    from clickhouse_connect.driver.exceptions import ClickHouseError
    from scalo.resilience import ServiceUnavailable

    from dfe_engine.clickhouse.quoting import quote_identifier
    from dfe_engine.hunts.hunt_output import matching_rows, row_alias
    from dfe_engine.hunts.rule_creation_service import RuleNotRunError

    if rule is None:
        try:
            rule = registry.get(name)
        except RuleNotFoundError:
            raise ProblemError(404, f"Rule '{name}' not found", code="not_found") from None

    service = _rule_service(settings)
    client = service._query_client()
    database, table, match_sql = _source_read(source_name, sources, schemas, settings, client)
    window = _cost_window(service, cost_window_minutes)

    def answer(
        *,
        estimate: CostEstimate,
        errors: list[SqlValidationError],
        columns: list[str] | None = None,
        rows: list[dict[str, Any]] | None = None,
        elapsed: float = 0.0,
        truncated: bool = False,
    ) -> RuleV2RunResponse:
        return RuleV2RunResponse(
            source=source_name,
            source_db=database,
            source_table=table,
            cost_window_minutes=estimate.window_minutes,
            cost_estimate=estimate,
            sql_errors=errors,
            columns=columns or [],
            results=rows or [],
            execution_time_ms=elapsed,
            truncated=truncated,
        )

    errors = list(compile_errors or []) or _where_errors(settings, rule.where_clause)
    if errors:
        return answer(estimate=_unmeasured_cost(window, "the detection was not run"), errors=errors)

    where = rule.where_clause
    if match_sql:
        # The match on its own line, so a rule ending in a line comment cannot comment it out.
        where = f"(\n{rule.where_clause.strip()}\n) AND (\n{match_sql}\n)"
    measured = rule.model_copy(
        update={"source_db": database, "source_table": table, "where_clause": where}
    )
    if tenant_ids is not None and not tenant_ids:
        return answer(
            estimate=service._preview_volume(measured, window, tenant_ids),
            errors=[SqlValidationError(message="the run may read no org's rows")],
        )
    estimate = service._preview_volume(measured, window, tenant_ids)
    if client is None:
        return answer(
            estimate=estimate,
            errors=[
                SqlValidationError(
                    message="ClickHouse is not configured, so the rule was not run",
                )
            ],
        )

    time_column = quote_identifier(service._hunts.checkpoint_timestamp_field)
    window_sql = f"{row_alias(where)}.{time_column} >= now() - INTERVAL {int(window)} MINUTE"
    limit = int(service._hunts.max_detections_per_run)
    inner = matching_rows(database, table, ("*",), where, window_sql, tenant_ids=tenant_ids)
    # One row past the limit tells a capped result from one that fits exactly.
    sql = f"SELECT * FROM {inner} LIMIT {limit + 1}"  # noqa: S608 - quoted names, integer limit, the condition is the rule
    started = time.perf_counter()
    try:
        result = service.run_rule(sql, database, table, tenant_ids)
    except RuleNotRunError as exc:
        return answer(
            estimate=estimate, errors=[SqlValidationError(message=f"The rule was not run: {exc}")]
        )
    except ServiceUnavailable:
        return answer(
            estimate=estimate,
            errors=[SqlValidationError(message="ClickHouse could not be reached")],
            elapsed=(time.perf_counter() - started) * 1000,
        )
    except ClickHouseError as exc:
        # The preview ran the same condition, so an unmeasured estimate carries the same
        # refusal. The SQL error says it once.
        if estimate.estimated_rows is None:
            estimate = _unmeasured_cost(window, "Not measured: the run failed, see the SQL error")
        logger.warning("on-demand rule run failed", rule_id=rule.rule_id, error=str(exc))
        unknown = unknown_field_error(exc)
        error = (
            _map_sql_errors([unknown])[0]
            if unknown is not None
            else SqlValidationError(message=caller_message(exc))
        )
        return answer(
            estimate=estimate,
            errors=[error],
            elapsed=(time.perf_counter() - started) * 1000,
        )
    columns = [str(column) for column in getattr(result, "column_names", ()) or ()]
    rows = [
        to_jsonable_python(dict(zip(columns, row, strict=True)), fallback=str)
        for row in result.result_rows
    ]
    return answer(
        estimate=estimate,
        errors=[],
        columns=columns,
        rows=rows[:limit],
        elapsed=(time.perf_counter() - started) * 1000,
        truncated=len(rows) > limit,
    )


def _refuse_detection(rule: Rule, sql_errors: list[SqlValidationError]) -> None:
    """Refuse, before anything is written, a detection a hunt cannot run.

    Raises:
        ProblemError: 422 ``invalid_sql`` or ``rule_matches_everything``.
    """
    if sql_errors:
        raise ProblemError(
            422,
            "Rule not saved: " + "; ".join(error.message for error in sql_errors),
            code=ErrorCode.INVALID_SQL,
            sql_errors=[error.model_dump(exclude_none=True) for error in sql_errors],
        )
    reason = match_everything(rule.where_clause, "the hunt's source")
    if reason:
        raise ProblemError(
            422,
            reason,
            code=ErrorCode.RULE_MATCHES_EVERYTHING,
            where_clause=rule.where_clause,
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


def _execution_cost(row: RuleExecutionRow) -> CostEstimate:
    """The stored estimate, or an unmeasured one when the fire did not record one."""
    if row.cost_estimate:
        try:
            return CostEstimate.model_validate_json(row.cost_estimate)
        except ValueError as exc:
            logger.warning(
                "stored hunt cost estimate does not parse",
                hunt=row.hunt_id,
                fire=row.fire,
                error=str(exc),
            )
    return CostEstimate(
        window_minutes=row.cost_window_minutes,
        warnings=["The alert volume was not measured for this execution."],
    )


def _rule_execution(row: RuleExecutionRow) -> RuleExecution:
    return RuleExecution(
        execution_id=f"{row.hunt_id}:{row.fire}",
        hunt_name=row.hunt_id,
        fire=row.fire,
        status=row.status,
        rows_returned=row.rows_returned,
        error=row.error or None,
        execution_time_ms=row.execution_time_ms,
        cost_window_minutes=row.cost_window_minutes,
        cost_estimate=_execution_cost(row),
    )


def _build_create_response(
    rule: Rule, sql_errors: list[SqlValidationError], *, hunts: Any = None
) -> RuleV2CreateResponse:
    return RuleV2CreateResponse(
        rule=_rule_to_response(
            rule,
            sql_errors=sql_errors,
            associated_hunt_count=_associated_hunt_counts(hunts).get(rule.rule_id, 0),
        ),
        sql_errors=sql_errors,
    )
