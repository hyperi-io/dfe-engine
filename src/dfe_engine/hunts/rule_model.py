"""Hunt Rule model -- Pydantic model for detection rule CRUD.

A Rule represents a user-defined detection query that scans a source
table and writes lean results (matched_uuid + rule metadata) to the
hunt results table.

Rules can be created two ways:
1. From user-supplied SQL (typically from HyperDX) via the RuleRewriter
2. From a CEL expression via transpile_to_clickhouse() for query pushdown

Both approaches can be combined: SQL provides structure, CEL adds
an additional pushdown filter ANDed into the WHERE clause.

Usage:
    from dfe_engine.hunts.rule_model import Rule, RuleCreate

    # Create from user SQL
    rule = Rule.from_create(
        RuleCreate(
            name="Windows Privilege Escalation",
            severity="high",
            user_sql="SELECT * FROM acme.windows_audit WHERE process_name = 'certutil.exe'",
        ),
        rule_id="win_priv_esc_01",
    )

    # Create from CEL expression (query pushdown)
    rule = Rule.from_create(
        RuleCreate(
            name="High-Value Transfers",
            severity="critical",
            cel_filter='severity == "critical" && amount > 10000',
            source="payment_events",
        ),
        rule_id="high_value_01",
    )
"""

from collections.abc import Callable, Collection
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from .rule_condition import RuleCondition, refuse_labels
from .rule_rewriter import ParsedRule, RuleRewriter

if TYPE_CHECKING:
    from scalo.expression import ProfileConfig

_SeverityValue = Literal["low", "medium", "high", "critical"]

SEVERITIES = frozenset(get_args(_SeverityValue))

SEVERITY_ORDER = {name: rank for rank, name in enumerate(get_args(_SeverityValue))}

SeverityName = Annotated[
    _SeverityValue, BeforeValidator(lambda v: v.lower() if isinstance(v, str) else v)
]
"""A severity as a list filter takes it, any case, so the spec carries the values as an enum."""

# A table's column names by database and table, or None when they can't be read.
type ColumnLookup = Callable[[str, str], Collection[str] | None]


def validate_severity(value: str) -> str:
    """Return *value* lower-cased when it names a severity.

    Raises:
        ValueError: *value* is not one of :data:`SEVERITIES`.
    """
    lowered = value.lower()
    if lowered not in SEVERITIES:
        raise ValueError(f"Invalid severity '{lowered}'. Valid: {', '.join(sorted(SEVERITIES))}")
    return lowered


Severity = Annotated[str, AfterValidator(validate_severity)]
"""A severity on a request model, so a bad one is a 422 on the field and not a failure deeper in."""


class RuleText(BaseModel):
    """A request whose fields a rule file stores."""

    @field_validator("*")
    @classmethod
    def _yaml_holds_it(cls, value: Any) -> Any:
        """Refuse U+0085 in any field, nested ones too. The YAML writer reads it back as a line break."""
        text = value.model_dump_json() if isinstance(value, BaseModel) else value
        if isinstance(text, str) and "\x85" in text:
            raise ValueError("may not hold the character U+0085 (next line)")
        return value


def _hunt_profile() -> ProfileConfig:
    """The CEL profile a rule's filter is held to: regex allowed, iteration and time refused.

    The filter is transpiled to ClickHouse SQL, where ``matches()`` becomes ``match()``.
    scalo's default refuses regex for the Rust services' per-record path, which a hunt
    filter never takes.
    """
    from scalo.expression import ProfileConfig

    return ProfileConfig(allow_regex=True)


def transpile_cel(cel_filter: str, columns: Collection[str] | None) -> str:
    """A rule's CEL filter as a ClickHouse WHERE fragment, with ``_json`` paths read typed.

    Given the source table's columns, a name the table has no column for reads
    as a ``_json`` path. With none, or a table without ``_json``, every name
    reads as a column.

    Raises:
        ExpressionError: *cel_filter* is not valid CEL or breaks the hunt profile.
        TranspileError: *cel_filter* has a form SQL can't express.
    """
    from scalo.expression import transpile_to_clickhouse

    from dfe_engine.services.schema.json_promotion_service import JSON_COLUMN

    json_columns = (JSON_COLUMN,)
    if not columns or JSON_COLUMN not in columns:
        return transpile_to_clickhouse(cel_filter, _hunt_profile(), json_columns=json_columns)
    return transpile_to_clickhouse(
        cel_filter,
        _hunt_profile(),
        json_columns=json_columns,
        columns=columns,
        json_fallback=JSON_COLUMN,
    )


def _source_columns(parsed: ParsedRule, columns_of: ColumnLookup | None) -> Collection[str] | None:
    """The columns of the rule's qualified source table, or None when there is no table to read."""
    if columns_of is None or not parsed.source_db or not parsed.source_table:
        return None
    return columns_of(parsed.source_db, parsed.source_table)


class RuleCreate(BaseModel):
    """Input model for creating a new detection rule.

    At least one of ``user_sql`` or ``cel_filter`` must be provided.
    When both are present, the CEL filter is transpiled to SQL and
    ANDed with the detection logic parsed from user_sql.
    """

    name: str = Field(..., description="Human-readable rule name")
    severity: str = Field(
        default="medium",
        description="Detection severity (low, medium, high, critical)",
    )
    user_sql: str | None = Field(
        default=None,
        description="User-supplied SQL SELECT statement",
    )
    cel_filter: str | None = Field(
        default=None,
        description="CEL expression for query pushdown (transpiled to SQL WHERE)",
    )
    condition: RuleCondition | None = Field(
        default=None,
        description="The structured condition ``user_sql`` was compiled from, kept so a builder can reopen it",
    )
    hunt_name: str | None = Field(
        default=None,
        description="Parent hunt name (optional -- may be assigned later)",
    )
    source: str | None = Field(
        default=None,
        description="Source name for SourceRegistry resolution (optional)",
    )

    @field_validator("severity")
    @classmethod
    def _validate_severity(cls, v: str) -> str:
        return validate_severity(v)

    @model_validator(mode="after")
    def _require_sql_or_cel(self) -> RuleCreate:
        if not self.user_sql and not self.cel_filter:
            raise ValueError("At least one of 'user_sql' or 'cel_filter' must be provided.")
        return self

    def parse(self, rewriter: RuleRewriter | None = None) -> ParsedRule:
        """Parse the user SQL using RuleRewriter.

        Returns:
            ParsedRule with extracted components. Returns an empty
            ParsedRule if no user_sql was provided.
        """
        if not self.user_sql:
            return ParsedRule()
        rw = rewriter or RuleRewriter()
        return rw.parse_user_sql(self.user_sql)


class Rule(BaseModel):
    """A detection rule ready for storage and execution.

    Contains the parsed detection logic, metadata, and the original
    user SQL for reference. Rules are immutable once created -- to
    modify, create a new version.

    The ``where_clause`` is the final SQL WHERE fragment used in hunt
    queries. It may originate from user SQL parsing, CEL transpilation,
    or both (ANDed together).
    """

    rule_id: str = Field(..., description="Unique rule identifier")
    name: str = Field(..., description="Human-readable rule name")
    description: str | None = Field(default=None, description="What the rule detects")
    severity: str = Field(default="medium", description="Detection severity")
    source_db: str | None = Field(default=None, description="Source database")
    source_table: str | None = Field(default=None, description="Source table name")
    where_clause: str = Field(default="", description="Detection logic (WHERE clause)")
    bound_condition: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The same logic as the hunt runner's batches read it, for a generated rule "
            "whose where_clause nobody has edited"
        ),
    )
    cel_filter: str | None = Field(
        default=None,
        description="Original CEL expression (before transpilation)",
    )
    condition: RuleCondition | None = Field(
        default=None,
        description=(
            "The structured condition ``original_sql`` was compiled from. None for a "
            "rule written as SQL"
        ),
    )
    had_select_star: bool = Field(default=False, description="Whether user used SELECT *")
    original_sql: str = Field(default="", description="Original user SQL")
    source_type: Literal["raw", "hyperdx"] | None = Field(
        default=None,
        description=(
            "How user_sql was written: raw, or hyperdx for SQL a Search view renders. "
            "Set by a rules-v2 save only, so absent for a v1 rule and any rule not written as SQL"
        ),
    )
    hunt_name: str | None = Field(default=None, description="Parent hunt name")
    source: str | None = Field(default=None, description="Source name for registry")
    warnings: list[str] = Field(default_factory=list, description="Parse warnings")
    sigma_rule_id: str | None = Field(
        default=None,
        description=(
            "Back-reference to the Sigma catalogue rule id this rule was generated "
            "from (None for hand-authored rules). Set by the sigma propagator."
        ),
    )
    sigma_provenance: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Generation marker for a Sigma-bound rule: the source it targets, the "
            "upstream change signal + local-edit/drift state captured from the "
            "catalogue at generation time, and a hash of the generated WHERE clause "
            "(used to detect a later hand-edit of the binding). None for "
            "hand-authored rules."
        ),
    )
    origin: dict[str, Any] | None = Field(
        default=None,
        description="The author and tags a generated rule's detections carry",
    )
    created_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
        description="Creation timestamp (ISO 8601)",
    )

    @field_serializer("condition")
    def _store_condition(self, condition: RuleCondition | None) -> dict[str, Any] | None:
        """Write only what the builder set, so the stored YAML stays short."""
        if condition is None:
            return None
        return condition.model_dump(exclude_defaults=True, exclude_none=True)

    def edit_of(self, stored: Rule) -> Rule:
        """This edit of *stored* with what an edit can't say: when it was made and where from.

        The bound condition stays while the WHERE it was written with does.
        """
        kept = ["created_at", "origin", "sigma_rule_id", "sigma_provenance"]
        if self.where_clause == stored.where_clause:
            kept.append("bound_condition")
        return self.model_copy(update={name: getattr(stored, name) for name in kept})

    @classmethod
    def from_create(
        cls,
        create: RuleCreate,
        rule_id: str,
        rewriter: RuleRewriter | None = None,
        columns_of: ColumnLookup | None = None,
        parsed: ParsedRule | None = None,
    ) -> Rule:
        """Create a Rule from a RuleCreate input.

        Handles three cases:
        1. SQL only -- parses user_sql for detection logic
        2. CEL only -- transpiles cel_filter to SQL WHERE clause
        3. Both -- parses SQL and ANDs transpiled CEL into where_clause

        Args:
            create: RuleCreate input with SQL and/or CEL filter.
            rule_id: Unique rule identifier.
            rewriter: Optional custom RuleRewriter instance.
            columns_of: Reads the source table's columns, so a CEL name the table
                has no column for reads from ``_json``. Without it, or with no
                qualified source table, every CEL name is read as a column.
            parsed: ``create.user_sql`` as the rewriter read it, where the caller
                already has it.

        Returns:
            Rule instance ready for storage.

        Raises:
            ExpressionError: If cel_filter is invalid CEL or violates DFE profile.
            TranspileError: If cel_filter cannot be transpiled to SQL.
        """
        if parsed is None:
            parsed = create.parse(rewriter)
        where_clause = parsed.where_clause
        warnings = list(parsed.warnings)

        # Transpile CEL filter to SQL and merge with parsed WHERE
        if create.cel_filter:
            # A filter that doesn't transpile is refused before ClickHouse is read.
            cel_sql = transpile_cel(create.cel_filter, None)
            columns = _source_columns(parsed, columns_of)
            if columns:
                cel_sql = transpile_cel(create.cel_filter, columns)

            if where_clause.strip():
                # Both SQL and CEL -- AND them together
                where_clause = f"({where_clause.strip()}) AND ({cel_sql})"
            else:
                where_clause = cel_sql

        return cls(
            rule_id=rule_id,
            name=create.name,
            severity=create.severity,
            source_db=parsed.source_db,
            source_table=parsed.source_table,
            where_clause=where_clause,
            cel_filter=create.cel_filter,
            condition=create.condition,
            had_select_star=parsed.had_select_star,
            original_sql=parsed.original_sql,
            hunt_name=create.hunt_name,
            source=create.source,
            warnings=warnings,
        )

    def validate_rule(self) -> list[str]:
        """Validate the rule for execution readiness.

        Returns:
            List of error strings (empty if valid).
        """
        errors: list[str] = []

        if not self.where_clause.strip():
            errors.append("Rule has empty detection logic (WHERE clause).")

        if not self.source_table and not self.source:
            errors.append("Rule has no source table or source name, so there is nothing to scan.")

        if self.cel_filter:
            from scalo.expression import validate as validate_cel

            cel_errors = validate_cel(self.cel_filter, _hunt_profile())
            if cel_errors:
                errors.append(f"CEL filter validation failed: {'; '.join(cel_errors)}")

        if refusal := refuse_labels(self.name, "", (), self.severity):
            errors.append(f"A detection can't carry what the rule says of itself: {refusal}.")

        if self.had_select_star:
            # Warning, not error -- the system rewrites to lean output
            pass

        return errors
