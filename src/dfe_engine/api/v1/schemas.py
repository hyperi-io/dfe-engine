#  Project:      dfe-engine
#  File:         src/dfe_engine/api/v1/schemas.py
#  Purpose:      REST API for schema management and DDL generation
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Schemas router -- schema versioning and DDL generation.

Wraps ``SchemaManager`` for version management and ``SchemaBuilderV2``
for DDL pipeline execution.
"""

from typing import Annotated, Any, Literal, cast

from fastapi import (
    APIRouter,
    Depends,
    File,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema
from scalo.api import (
    DryRun,
    ListParams,
    ListQuery,
    McpHints,
    Page,
    ProblemError,
    filter_by_search,
    list_query,
    paginate,
    scalo_extra,
    sort_by_order,
)

from dfe_engine.api.body_limits import own_limit, refuse_declared_oversize, too_large
from dfe_engine.api.deps import (
    ClickHouseClient,
    CurrentUser,
    SchemaReg,
    SourceReg,
    get_field_map_registry_optional,
    held_tenant_ids,
    require_action,
    require_own_org_action,
    ttl_settings,
)
from dfe_engine.api.errors import (
    engine_message,
    no_schema_error,
    raise_exchange_http,
)
from dfe_engine.api.middleware.console_reads import read_under_budget_on_dry_run
from dfe_engine.api.review import routing_audit_detail, set_review_headers
from dfe_engine.api.v1.sources import require_source_readable
from dfe_engine.api.write_turn import WRITE_TURN
from dfe_engine.auth.audit import audit_resource_change
from dfe_engine.auth.rbac_scopes import scopes_dict
from dfe_engine.core_resources.yaml_resource_type import (
    CORE_RESOURCE_MUTATION_MESSAGE,
    ResourceType,
)
from dfe_engine.exchange.models import MetaSchemaExport, MetaSchemaImportResult
from dfe_engine.exchange.schemas import (
    ExchangeError,
    apply_meta_schema_export,
    build_meta_schema_export,
)
from dfe_engine.gitcrud.routing import ReviewRouting
from dfe_engine.schema.applier import SchemaApplyError
from dfe_engine.schema.column_query import filter_columns
from dfe_engine.schema.core_schema import landing_table_name
from dfe_engine.schema.derived_registry import derived_reference_root
from dfe_engine.schema.models import (
    MetaSchema,
    MetaSchemaAddVersionRequest,
    MetaSchemaCreateRequest,
    MetaSchemaGetResponse,
    MetaSchemaUpdateRequest,
    MetaSchemaVersionWriteResponse,
    SchemaSummaryObject,
    SchemaSummaryPage,
    SchemaVersionGet,
    meta_schema_from_create,
    meta_schema_version_write_response,
)
from dfe_engine.schema.models import (
    SchemaColumn as MetaSchemaColumn,
)
from dfe_engine.schema.schema_loader import current_profile_version
from dfe_engine.services.schema.elastic_schema_service import (
    ElasticSchemaConversionError,
    ElasticSchemaService,
)
from dfe_engine.source.models import (
    PROMOTED_FIELD_TYPE,
    Source,
    SourceHeader,
    SourceMatch,
    SourceWriteRequest,
    apply_source_write_update,
)
from dfe_engine.source.registry import SourceNotFoundError, SourceValidationError
from dfe_engine.source.type_registry import TypeRegistry

router = APIRouter(prefix="/schemas", tags=["schemas"], dependencies=[WRITE_TURN])


async def _read_upload_capped(upload: UploadFile, *, max_bytes: int, read_chunk_size: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    chunk_cap = min(read_chunk_size, max_bytes + 1)
    while True:
        chunk = await upload.read(chunk_cap)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise too_large(
                "upload_too_large",
                f"Upload exceeds maximum size ({max_bytes} bytes) for this endpoint",
            )
        chunks.append(chunk)
    return b"".join(chunks)


# -- Response models -----------------------------------------


class SchemaColumn(BaseModel):
    """A column in a schema definition."""

    model_config = {"populate_by_name": True}

    name: str
    type: str
    use_case: str = ""
    attribute: list[str] | None = None
    description: str = ""
    field_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("_field_type", "field_type"),
        serialization_alias="_field_type",
        description="Column classification (e.g. base); stored as _field_type in YAML",
    )


def _normalize_attribute(value: Any) -> list[str] | None:
    """Match meta-schema column ``attribute``: list[str] | None."""
    if value is None or value == [] or value == "":
        return None
    if isinstance(value, str):
        return [value]
    return list(value)


def _composed_column_to_api(col: Any) -> SchemaColumn:
    return SchemaColumn(
        name=col.name,
        type=col.type,
        use_case=getattr(col, "use_case", "") or "",
        attribute=_normalize_attribute(getattr(col, "attribute", None)),
        description=getattr(col, "comment", None) or getattr(col, "description", "") or "",
        field_type=getattr(col, "field_type", None),
    )


def _meta_schema_resource_type(
    schema_registry: SchemaReg,
    *,
    meta_schema_ref: str | None,
) -> ResourceType:
    if not meta_schema_ref:
        return "custom"
    from dfe_engine.schema.registry import SchemaNotFoundError, canonical_schema_path

    try:
        canonical = canonical_schema_path(meta_schema_ref.removesuffix(".yaml"))
        return schema_registry.get_schema(canonical).resource_type
    except SchemaNotFoundError, ValueError:
        return "custom"


class DDLResult(BaseModel):
    """Generated DDL output."""

    source_name: str
    create_table: str = Field(description="CREATE TABLE DDL")
    views: dict[str, str] = Field(default_factory=dict, description="View name -> DDL")


class SchemaBuildResult(BaseModel):
    """Result of building a schema from a source."""

    source_name: str
    version: str = ""
    columns: list[SchemaColumn]
    ddl: DDLResult | None = None


class SourceSchemaColumnsResponse(Page[SchemaColumn]):
    """Composed source columns plus meta-schema ``resource_type``."""

    resource_type: ResourceType = Field(
        default="custom",
        description="resource_type from the source version's meta-schema, when configured",
    )


# -- JSON field promotion models -----------------------------


class DraftColumn(BaseModel):
    """A ready-to-send meta-schema column derived from a discovered JSON path.

    Shaped to drop straight into ``MetaSchemaAddVersionRequest.columns`` (the
    create-version endpoint) or a new meta-schema's version -- the UI sends these
    verbatim, no field mapping. ``type`` is derived from the first observed
    ClickHouse type. For a multi-type path (``is_consistent=false``) confirm it
    before saving.
    """

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    name: str = Field(
        description=(
            "Server-derived snake_case column name for the path. camelCase is split, "
            "dots and non-identifier characters become underscores, a leading digit is "
            "prefixed with 'f_', and a numeric suffix ('_2', '_3', ...) is added to avoid "
            "colliding with an existing column name."
        )
    )
    type: str = Field(
        description=(
            "DFE primitive type mapped from the first observed ClickHouse type "
            "(e.g. string, integer, float, boolean, datetime, date, uuid, ip; compound or "
            "unknown types fall back to 'json'). For a multi-type path this is a best-effort "
            "guess from the first type -- check the enclosing 'is_consistent' before saving."
        )
    )
    attribute: list[str] = Field(
        default_factory=list,
        description=(
            "ClickHouse storage attributes for the column (e.g. 'nullable', "
            "'not_null'). Empty for a plain column. How many distinct values "
            "the column holds is declared apart, as 'cardinality'."
        ),
    )
    use_case: str | None = Field(
        default=None,
        description=(
            "The question the column is asked, which decides the index generated "
            "for it (dimension, exact_match, range, word_search, substring_search, "
            "key_search, similarity_search(<dims>)), or null for no index. The full "
            "vocabulary is the type registry's, in dfe-schemas registries/types.yaml. "
            "Always null on a discovered draft -- set it in the editor if you want "
            "an index."
        ),
    )
    expr: str = Field(
        description=(
            "DFE directive used as the column's expression. A promoted column carries "
            "'@source: <path>' with the bare record path, which is what dfe-loader reads "
            "to fill it on ingest (e.g. '@source: user.email')."
        )
    )
    comment: str | None = Field(
        default=None, description="Human-readable column description (defaults to the source path)."
    )
    field_type: str = Field(
        ...,
        validation_alias=AliasChoices("_field_type", "field_type"),
        serialization_alias="_field_type",
        description="Column classification for JSON promotion drafts (always 'promoted').",
    )


def _draft_column(col: Any) -> DraftColumn:
    """Same ``DraftColumn`` payload json-paths returns for a promoted column."""
    return DraftColumn(
        name=col.name,
        type=col.type,
        attribute=list(col.attribute or []),
        use_case=col.use_case,
        expr=col.expr or "",
        comment=col.comment,
        field_type=col.field_type or PROMOTED_FIELD_TYPE,
    )


class JsonPathInfo(BaseModel):
    """One JSON path discovered inside a source's ``_json`` column."""

    path: str = Field(
        description="Dotted path to the field inside the _json column (e.g. 'user.email')."
    )
    types: list[str] = Field(
        description=(
            "Distinct ClickHouse types observed for this path across the scanned rows, in "
            "first-seen order. More than one entry means the field is stored as different "
            "types in different rows (e.g. ['Int64', 'String'])."
        )
    )
    is_consistent: bool = Field(
        description=(
            "True when the path has exactly one observed ClickHouse type (len(types) == 1). "
            "False means the type varies row to row, so the derived 'column.type' is only a "
            "best-effort guess from the first type and should be confirmed before promoting."
        )
    )
    promoted_to: str | None = Field(
        default=None,
        description=(
            "Name of the existing meta-schema column this path is already promoted into, or "
            "null if not yet promoted. Only ever populated when discovering against a source "
            "that already has a meta_schema; always null while discovering against the "
            "catch-all landing table."
        ),
    )
    column: DraftColumn = Field(
        description=(
            "Ready-to-send meta-schema column derived from this path. Post it verbatim to the "
            "create-meta-schema-version endpoint (no client-side type mapping needed)."
        )
    )
    coverage_pct: float | None = Field(
        default=None,
        description=(
            "Percentage of scanned rows (0-100) in which this path is present and non-null. "
            "Only populated with '?stats=true'. Low coverage (e.g. 0.5%) flags a rare or "
            "optional field you may not want to promote."
        ),
    )
    distinct_count: int | None = Field(
        default=None,
        description=(
            "Approximate number of distinct values for this path -- a HyperLogLog estimate "
            "(uniqHLL12), not an exact count. Only populated with '?stats=true'. Useful for "
            "gauging cardinality, e.g. when choosing an index type."
        ),
    )
    samples: list[str] | None = Field(
        default=None,
        description=(
            "Up to N random, distinct example values for this path, rendered as strings. "
            "Only populated with '?samples=N'."
        ),
    )


class JsonPathsResponse(BaseModel):
    """Discovered JSON paths for a source."""

    source_name: str = Field(description="The source these paths were discovered for.")
    version: str = Field(
        description=(
            "Source version the discovery ran against. Compare it to the source's "
            "`current`: a version that is behind, or one not yet deployed, reads the "
            "landing table rather than the source's own, which is why an empty `paths` "
            "list can mean 'looked somewhere else' rather than 'nothing to promote'."
        )
    )
    table: str = Field(
        description=(
            "Fully-qualified ClickHouse table actually queried ('db.table'). The source's "
            "own table when the selected version has a meta_schema, otherwise the shared "
            "catch-all landing table."
        )
    )
    json_column: str = Field(description="Name of the JSON column inspected (always '_json').")
    paths: list[JsonPathInfo] = Field(
        description="One entry per distinct JSON path found in the column."
    )


class SampleRowsResponse(BaseModel):
    """Random sample rows for a source, scoped to its match rule."""

    class PromotedJsonField(BaseModel):
        """A JSON path already materialized as a typed meta-schema column."""

        name: str = Field(description="Promoted column name in the meta-schema")
        key: str = Field(
            description=(
                "Where the promoted value also sits in the JSON column "
                "(e.g. ``_json.CloudTrailEvent.tlsDetails.cipherSuite``)"
            )
        )

    class MatchTest(BaseModel):
        """One branch of an any group a sample was filtered on."""

        field: str = Field(description="Field the branch reads, a dotted path into the record")
        operator: str = Field(
            description="How the branch compares the field (equals, includes, ...)"
        )
        value: str | None = Field(
            default=None, description="Value the branch compares with, null for exists"
        )

    source_name: str = Field(description="The source these rows were sampled for.")
    table: str = Field(
        description=(
            "Fully-qualified ClickHouse table actually sampled ('db.table'). The source's "
            "own table when the selected version has a meta_schema, otherwise the shared "
            "catch-all landing table."
        )
    )
    match_field: str | None = Field(
        default=None,
        description=(
            "Match field rows were filtered on, or null when the source owns its own table "
            "(whole-table sample) or the match is an any group (see match_any)."
        ),
    )
    match_value: str | None = Field(
        default=None,
        description="Match value rows were filtered on, or null for a whole-table sample.",
    )
    match_operator: str | None = Field(
        default=None,
        description="Match operator used when filtering (equals, exists, includes, ...).",
    )
    match_any: list[SampleRowsResponse.MatchTest] = Field(
        default_factory=list,
        description=(
            "The branches of an any group rows were filtered on: a row is kept when any one "
            "holds. Empty for a single test, a whole-table sample or a source that owns its table."
        ),
    )
    columns: list[str] = Field(description="Column names present in the sampled rows.")
    rows: list[dict[str, Any]] = Field(
        description="Sampled rows, each a column-name -> value mapping. Empty when nothing matched."
    )
    promoted: list[SampleRowsResponse.PromotedJsonField] = Field(
        default_factory=list,
        description=(
            "JSON paths already promoted on the source version's meta-schema "
            "(empty when the version has no meta_schema or no promoted columns)"
        ),
    )


class PromoteFieldRequest(BaseModel):
    """Promote one or more JSON paths into dedicated typed columns."""

    json_path: str | list[str] = Field(
        description="JSON path (e.g. user.email) or a list of paths for batch promotion",
    )
    column_name: str | None = Field(
        default=None,
        description="Target column name (single promotion only; batch uses suggested names)",
    )
    data_type: str | None = Field(
        default=None,
        description="DFE primitive override; auto-derived from the JSON type when omitted",
    )
    use_case: str | None = Field(
        default=None,
        description=(
            "The question the promoted column is asked, which decides the index "
            "generated for it (dimension, exact_match, range, word_search, "
            "substring_search, key_search, similarity_search(<dims>)), or null for "
            "no index. Validated against the type registry dfe-schemas ships as "
            "registries/types.yaml, so it follows the registry rather than a list "
            "held here."
        ),
    )
    atomic: bool = Field(
        default=True,
        description="When true, all paths succeed or none commit; else best-effort",
    )
    schema_path: str | None = Field(
        default=None,
        description=(
            "Meta-schema path when the source version has no meta_schema assigned "
            "(forbidden if meta_schema is already set on the source)"
        ),
    )

    @model_validator(mode="after")
    def _validate_shape(self) -> PromoteFieldRequest:
        if isinstance(self.json_path, list):
            if not self.json_path:
                raise ValueError("json_path list must not be empty")
            if self.column_name is not None:
                raise ValueError("column_name cannot be set for batch promotion")
        # The use case applies to every path in the request, so an unknown one is
        # rejected here rather than reported per path.
        if self.use_case is not None:
            from dfe_engine.source.type_registry import (
                InvalidUseCaseError,
                TypeRegistry,
                split_use_case,
            )

            registry = TypeRegistry.default()
            try:
                name, _ = split_use_case(self.use_case)
            except InvalidUseCaseError as exc:
                raise ValueError(str(exc)) from exc
            if name not in registry.use_cases:
                raise ValueError(
                    f"unknown use_case {self.use_case!r}. Valid: {', '.join(registry.use_cases)}"
                )
        return self


class PromoteResult(BaseModel):
    """Per-path outcome of a promotion."""

    json_path: str
    status: Literal["ok", "error"]
    column_name: str | None = None
    data_type: str | None = None
    use_case: str | None = None
    copy_cel: str | None = Field(
        default=None,
        description="Where the value also sits in the JSON column (e.g. '_json.user.email').",
    )
    error: str | None = None


class SchemaDiff(BaseModel):
    """Proposed schema change returned by ``?dry_run=true``."""

    new_columns: list[DraftColumn]
    ddl: list[str] = Field(default_factory=list, description="ALTER statements that would run")
    copy_directives: list[str] = Field(
        default_factory=list,
        description=(
            "Directive each new column carries in its ClickHouse COMMENT "
            "(e.g. '@source: user.email')."
        ),
    )


class PromoteFieldResponse(BaseModel):
    """Result of a promote-field call."""

    source_name: str
    schema_version: str | None = Field(
        default=None, description="New schema version, or null on dry_run / no commit"
    )
    results: list[PromoteResult]
    diff: SchemaDiff | SkipJsonSchema[None] = Field(
        default=None,
        description="Populated only when dry_run=true",
        exclude_if=lambda v: v is None,
    )


# -- Endpoints -----------------------------------------------
_SEARCH_FIELDS = ("path",)


SchemasList = Annotated[
    ListQuery,
    Depends(
        list_query(
            order_by=("path", "current", "updated_at"), tiebreak="path", search=_SEARCH_FIELDS
        )
    ),
]


@router.get(
    "",
    response_model=SchemaSummaryPage,
    dependencies=[Depends(require_action(scopes_dict["schema_read"]))],
)
def list_schemas(
    user: CurrentUser,
    registry: SchemaReg,
    query: SchemasList,
    schema_type: list[str] | None = Query(
        None,
        description=(
            "Filter by top-level schema path segment (repeat param for multiple), "
            "e.g. meta, common-header, additional, hunt-results"
        ),
    ),
):
    """List all meta schemas with optional filtering."""
    raw = registry.list_schemas()
    if schema_type:
        raw = [
            row for row in raw if str(row.get("path", "")).strip("/").split("/")[0] in schema_type
        ]
    raw = filter_by_search(raw, query)
    raw = sort_by_order(raw, query.order_by)
    summaries = [
        SchemaSummaryObject(
            name=schema["path"],
            resource_type=schema.get("resource_type", "custom"),
            current=schema["current"],
            versions=schema["versions"],
            updated_at=schema["updated_at"],
            column_count=schema["column_count"],
        )
        for schema in raw
    ]
    return SchemaSummaryPage.from_summaries(summaries, query, bound={"schema_type": schema_type})


class _FromRegistry(BaseModel):
    """Built from the registry's frozen entries, which are not dicts."""

    model_config = ConfigDict(from_attributes=True)


class VocabularyPrimitive(_FromRegistry):
    """A primitive a column may declare."""

    name: str
    label: str
    ch_type: str = Field(description="The ClickHouse type the primitive maps to.")


class VocabularyUseCase(_FromRegistry):
    """An index use case: the question the user asks of a column."""

    name: str
    label: str
    description: str = Field(description="The question the use case answers, in plain words.")
    valid_primitives: list[str]
    parameters: list[str] = Field(
        description="Arguments the use case takes in brackets, such as dims for similarity_search."
    )
    retired_names: list[str] = Field(
        description="Names this use case replaced. A stored column may still carry one."
    )


class VocabularyAttribute(_FromRegistry):
    """An attribute a column may carry."""

    name: str
    label: str
    valid_primitives: list[str]


class VocabularyOverrideParameter(_FromRegistry):
    """An argument an override type takes, and the input a form shows for it."""

    name: str = Field(description="The name the template wraps in braces.")
    label: str
    kind: Literal["integer", "text"]


class VocabularyChOverride(_FromRegistry):
    """A ClickHouse type offered as an override, and the primitive it refines."""

    value: str
    label: str
    primitive: str
    parameters: list[VocabularyOverrideParameter] = Field(
        description="Inputs the type needs, in the order the type takes them."
    )
    template: str | None = Field(
        description="The override text with each parameter in braces; null when it takes none."
    )
    hint: str = Field(description="A note to show beside the option, empty when there is none.")


class VocabularyCardinality(_FromRegistry):
    """The cardinalities a column may declare."""

    values: list[str]
    default: str = Field(description="What a column that declares none is read as.")
    labels: dict[str, str] = Field(description="The label to show for each value.")
    retired_attributes: dict[str, str] = Field(
        description="A retired attribute and the cardinality a column holding it reads as."
    )


class SchemaVocabulary(_FromRegistry):
    """What a schema form may offer, read from the dfe-schemas registry the engine runs."""

    cardinality: VocabularyCardinality
    primitives: list[VocabularyPrimitive]
    use_cases: list[VocabularyUseCase]
    attributes: list[VocabularyAttribute]
    ch_overrides: list[VocabularyChOverride]


@router.get(
    "/vocabulary",
    openapi_extra=scalo_extra(mcp=McpHints()),
    response_model=SchemaVocabulary,
    dependencies=[Depends(require_action(scopes_dict["schema_read"]))],
)
def get_schema_vocabulary(user: CurrentUser) -> SchemaVocabulary:
    """Get what a column's type, use case and attribute values mean, and every value each may take."""
    vocabulary = TypeRegistry.default().vocabulary()
    return SchemaVocabulary.model_validate(
        {
            "cardinality": vocabulary.cardinality,
            "primitives": vocabulary.primitives,
            "use_cases": vocabulary.use_cases,
            "attributes": vocabulary.attributes,
            "ch_overrides": vocabulary.ch_override_options,
        }
    )


@router.get(
    "/definitions/{schema_path:path}/versions/columns",
    response_model=MetaSchemaGetResponse,
    dependencies=[Depends(require_action(scopes_dict["schema_read"]))],
)
def get_meta_schema(
    schema_path: str,
    user: CurrentUser,
    registry: SchemaReg,
    query: ListParams,
    version: str = Query(..., description="Schema version to return (required)"),
    search: str | None = Query(
        None,
        description="Case-insensitive substring search across all column fields",
    ),
    name: str | None = Query(None, description="Filter by name (substring)"),
    type_filter: str | None = Query(
        None,
        alias="type",
        description="Filter by type (substring)",
    ),
    use_case: str | None = Query(None, description="Filter by use_case (substring)"),
    expr: str | None = Query(None, description="Filter by expr (substring)"),
    comment: str | None = Query(None, description="Filter by comment (substring)"),
    attribute: str | None = Query(None, description="Filter by attribute (substring)"),
    searchable_columns: list[str] | None = Query(
        None,
        description=(
            "Fields to apply ``search`` against (name, type, type_filter, use_case, "
            "expr, comment, attribute). Defaults to all column fields."
        ),
    ),
) -> MetaSchemaGetResponse:
    """Get one meta-schema definition by registry path (e.g. ``aws/cloudtrail``).

    ``items`` is a page of the selected version's columns, after search and filters.
    """
    from dfe_engine.schema.registry import (
        SchemaNotFoundError,
        SchemaValidationError,
        canonical_schema_path,
    )

    try:
        canonical_path = canonical_schema_path(schema_path)
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    try:
        meta = registry.get_schema(canonical_path)
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found")
    if version not in meta.versions:
        raise ProblemError(
            404, f"Version {version!r} not found for schema {canonical_path!r}", code="not_found"
        )
    ver = meta.versions[version]
    version_ids = list(meta.versions.keys())
    try:
        filtered = filter_columns(
            ver.columns,
            search=search,
            name=name,
            type=type_filter,
            use_case=use_case,
            expr=expr,
            comment=comment,
            attribute=attribute,
            searchable_columns=searchable_columns,
        )
    except ValueError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc
    filters = {"search": search, "name": name, "type": type_filter, "use_case": use_case}
    filters |= {"expr": expr, "comment": comment, "attribute": attribute}
    page = paginate(
        filtered,
        query,
        bound={**filters, "version": version, "searchable_columns": searchable_columns},
    )
    return MetaSchemaGetResponse(
        **dict(page),
        resource_type=meta.resource_type,
        current=meta.current,
        selected=version,
        version=SchemaVersionGet(date=ver.date, type=ver.type, summary=ver.summary),
        path=canonical_path,
        versions=version_ids,
    )


@router.post(
    "/definitions/{schema_path:path}/versions",
    response_model=MetaSchemaVersionWriteResponse,
    dependencies=[Depends(require_action(scopes_dict["schema_write"]))],
    status_code=status.HTTP_201_CREATED,
)
def add_meta_schema_version(
    schema_path: str,
    body: MetaSchemaAddVersionRequest,
    user: CurrentUser,
    registry: SchemaReg,
    response: Response,
) -> MetaSchemaVersionWriteResponse:
    """Add a new meta-schema version (bumps semver from current and sets it current)."""
    from dfe_engine.schema.registry import (
        SchemaNotFoundError,
        SchemaValidationError,
        canonical_schema_path,
    )
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.schema.schema_manager import (
        SchemaVersionError,
        add_version_in,
        next_version_for_type,
    )

    try:
        canonical_path = canonical_schema_path(schema_path)
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    if not body.columns:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "columns must contain at least one column",
            code="validation_error",
        )

    try:
        current = registry.get_schema_current_version(canonical_path)
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found") from None
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    version_type = body.type
    new_ver = next_version_for_type(current, version_type)
    routing = ReviewRouting()

    try:
        if registry.schema_version_exists(canonical_path, new_ver):
            raise SchemaVersionError(f"Version {new_ver!r} already exists")
        col_dicts = [col.to_yaml_dict() for col in body.columns]
        saved = registry.edit_schema(
            canonical_path,
            lambda doc: add_version_in(
                doc,
                new_ver,
                col_dicts,
                origin=canonical_path,
                type=version_type,
                summary=body.summary or "",
                set_current=True,
            ),
            message=f"schema: add {new_ver} to {canonical_path}",
            created_by=user.user_id,
            routing=routing,
        )
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found") from None
    except (SchemaVersionError, SchemaValidationError) as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc
    except SchemaLoadError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="schema_error"
        ) from exc

    audit_resource_change(
        user.user_id, "meta_schema", canonical_path, "updated", routing_audit_detail(routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    return meta_schema_version_write_response(saved, path=canonical_path)


@router.delete(
    "/definitions/{schema_path:path}/versions/{version}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_action(scopes_dict["schema_delete"]))],
)
def delete_meta_schema_version(
    schema_path: str,
    version: str,
    user: CurrentUser,
    registry: SchemaReg,
    response: Response,
) -> None:
    """Delete a specific meta-schema version.

    Core schemas are blocked by the core-resource guard (HTTP 409). The last
    remaining version cannot be deleted -- delete the schema instead.
    """
    from dfe_engine.schema.registry import (
        SchemaNotFoundError,
        SchemaValidationError,
        canonical_schema_path,
    )
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.schema.schema_manager import SchemaVersionError, delete_version_in

    try:
        canonical_path = canonical_schema_path(schema_path)
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    try:
        meta = registry.get_schema(canonical_path)
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found") from None

    if version not in meta.versions:
        raise ProblemError(
            404, f"Version {version!r} not found for schema {canonical_path!r}", code="not_found"
        )

    routing = ReviewRouting()
    try:
        registry.edit_schema(
            canonical_path,
            lambda doc: delete_version_in(doc, version, origin=canonical_path),
            message=f"schema: delete {version} from {canonical_path}",
            created_by=user.user_id,
            routing=routing,
        )
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found") from None
    except (SchemaVersionError, SchemaValidationError) as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc
    except SchemaLoadError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="schema_error"
        ) from exc

    audit_resource_change(
        user.user_id, "meta_schema", canonical_path, "updated", routing_audit_detail(routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )


@router.post(
    "/definitions/{schema_path:path}",
    response_model=MetaSchema,
    dependencies=[Depends(require_action(scopes_dict["schema_write"]))],
    status_code=status.HTTP_201_CREATED,
)
def create_meta_schema(
    schema_path: str,
    user: CurrentUser,
    registry: SchemaReg,
    body: MetaSchemaCreateRequest,
    response: Response,
) -> MetaSchema:
    """Create a new meta-schema at the given registry path (parent path + schema name)."""
    from dfe_engine.schema.registry import SchemaValidationError, canonical_schema_path
    from dfe_engine.schema.schema_manager import SchemaManager, SchemaVersionError

    try:
        canonical_path = canonical_schema_path(schema_path)
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    if body.path is not None:
        try:
            body_path = canonical_schema_path(body.path)
        except SchemaValidationError as exc:
            raise ProblemError(
                status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
            ) from exc
        if body_path != canonical_path:
            raise ProblemError(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"Body path {body.path!r} must match URL path {schema_path!r}",
                code="path_mismatch",
            )
    if registry.find_schema_at_location(canonical_path) is not None:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"A meta-schema already exists at {canonical_path!r}. "
            f"Change it with PATCH /api/v1/schemas/definitions/{canonical_path}, "
            "which adds a version, or DELETE it first",
            code="validation_error",
        )
    to_save = meta_schema_from_create(body, path=canonical_path)

    try:
        SchemaManager.validate_meta_schema_columns(to_save)
    except SchemaVersionError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    routing = ReviewRouting()
    try:
        saved = registry.save_schema(
            to_save,
            created_by=user.user_id,
            description=f"schema: create {canonical_path}",
            routing=routing,
        )
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc
    audit_resource_change(
        user.user_id, "meta_schema", canonical_path, "created", routing_audit_detail(routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    return saved.model_copy(update={"path": canonical_path})


@router.patch(
    "/definitions/{schema_path:path}",
    response_model=MetaSchemaVersionWriteResponse,
    dependencies=[Depends(require_action(scopes_dict["schema_write"]))],
)
def update_meta_schema(
    schema_path: str,
    body: MetaSchemaUpdateRequest,
    user: CurrentUser,
    registry: SchemaReg,
    response: Response,
    version: str | None = Query(
        None,
        description="Version to update summary for (required when summary is set)",
    ),
) -> MetaSchemaVersionWriteResponse:
    """Update meta-schema metadata: current pointer or a version summary."""
    from dfe_engine.schema.registry import (
        SchemaNotFoundError,
        SchemaValidationError,
        canonical_schema_path,
    )
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.schema.schema_manager import (
        SchemaVersionError,
        set_current_in,
        set_summary_in,
    )

    try:
        canonical_path = canonical_schema_path(schema_path)
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    try:
        meta = registry.get_schema(canonical_path)
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found")

    if body.summary is not None and not version:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Query parameter 'version' is required when updating summary",
            code="validation_error",
        )
    if version and version not in meta.versions:
        raise ProblemError(
            404, f"Version {version!r} not found for schema {canonical_path!r}", code="not_found"
        )

    def apply(doc: dict[str, Any]) -> None:
        # The guard above rejects a summary without a version.
        if body.summary is not None and version is not None:
            set_summary_in(doc, version, body.summary, origin=canonical_path)
        if body.current is not None:
            set_current_in(doc, body.current, origin=canonical_path)

    routing = ReviewRouting()
    try:
        saved = registry.edit_schema(
            canonical_path,
            apply,
            message=f"schema: update {canonical_path}",
            created_by=user.user_id,
            routing=routing,
        )
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found") from None
    except (SchemaVersionError, SchemaValidationError) as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc
    except SchemaLoadError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="schema_error"
        ) from exc

    audit_resource_change(
        user.user_id, "meta_schema", canonical_path, "updated", routing_audit_detail(routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    return meta_schema_version_write_response(saved, path=canonical_path)


@router.delete(
    "/definitions/{schema_path:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_action(scopes_dict["schema_delete"]))],
)
def delete_meta_schema(
    schema_path: str,
    user: CurrentUser,
    registry: SchemaReg,
    response: Response,
) -> None:
    """Delete a meta-schema definition by registry path."""
    from dfe_engine.schema.registry import SchemaNotFoundError, SchemaValidationError

    try:
        registry.get_schema(schema_path)
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found")
    routing = ReviewRouting()
    try:
        registry.delete_schema(schema_path, created_by=user.user_id, routing=routing)
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc
    audit_resource_change(
        user.user_id, "meta_schema", schema_path, "deleted", routing_audit_detail(routing)
    )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )


@router.get(
    "/definitions/{schema_path:path}/export",
    response_model=MetaSchemaExport,
    openapi_extra=scalo_extra(verb="export"),
    response_model_exclude_none=True,
    dependencies=[Depends(require_action(scopes_dict["schema_read"]))],
)
def export_meta_schema(
    schema_path: str,
    user: CurrentUser,
    registry: SchemaReg,
    version: str | None = Query(
        None,
        description=(
            "Single version to export. Omitted exports the whole history of a custom "
            "schema, and pins a core one at its current version."
        ),
    ),
) -> MetaSchemaExport:
    """Export one meta schema as a document another deployment can import.

    A ``resource_type: core`` schema exports as a REFERENCE -- its path and the
    version it was read at -- and never as a copy of its columns: dfe-schemas ships
    and updates those definitions, so an embedded copy would fork the read-only
    schema on every import.
    """
    from dfe_engine.schema.registry import (
        SchemaNotFoundError,
        SchemaValidationError,
        canonical_schema_path,
    )

    try:
        canonical_path = canonical_schema_path(schema_path)
    except SchemaValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    try:
        return build_meta_schema_export(registry, canonical_path, version=version)
    except SchemaNotFoundError:
        raise ProblemError(404, f"Schema {schema_path!r} not found", code="not_found") from None
    except ExchangeError as exc:
        raise_exchange_http(exc)


@router.post(
    "/import",
    response_model=MetaSchemaImportResult,
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {
            "description": (
                "A meta schema already exists at the document's path, or that path holds a "
                "core schema no import may overwrite (code conflict)"
            ),
        },
    },
    dependencies=[Depends(require_action(scopes_dict["schema_write"]))],
)
def import_meta_schema(
    body: MetaSchemaExport,
    user: CurrentUser,
    registry: SchemaReg,
    response: Response,
) -> MetaSchemaImportResult:
    """Import a meta-schema document exported from another deployment.

    A custom document is written through the schema registry. A core document
    names a schema dfe-schemas already put here: it is RESOLVED against the local
    registry at its pinned version and nothing is written, so the read-only
    definition is never forked.
    """
    routing = ReviewRouting()
    try:
        result = apply_meta_schema_export(registry, body, created_by=user.user_id, routing=routing)
    except ExchangeError as exc:
        raise_exchange_http(exc)
    if result.action == "created":
        audit_resource_change(
            user.user_id, "meta_schema", result.path, "created", routing_audit_detail(routing)
        )
    set_review_headers(
        response, review_required=routing.review_required, pr_url=routing.first_pr_url
    )
    return result


@router.post(
    "/elastic-converter",
    response_model=list[MetaSchemaColumn],
    responses={
        413: {
            "description": (
                "Upload or declared Content-Length exceeds api.elastic_converter_max_upload_bytes "
                "(HTTP 413, code upload_too_large). Tune via DFE_ENGINE_API_ELASTIC_CONVERTER_* env vars."
            ),
        },
    },
    dependencies=[Depends(require_action(scopes_dict["schema_read"]))],
)
@own_limit(
    "api.elastic_converter_max_upload_bytes",
    lambda settings: (
        settings.api.elastic_converter_max_upload_bytes
        + settings.api.elastic_converter_content_length_slack_bytes
    ),
)
async def elastic_converter(
    request: Request,
    user: CurrentUser,
    file: UploadFile = File(...),
) -> list[MetaSchemaColumn]:
    """Extract meta-schema columns from an Elasticsearch index template JSON file.

    Accepts Beat-style exports with ``template.mappings.properties`` or API-style
    ``mappings.properties``. Column layout follows curated YAML conventions
    (snake_case ``name``, ``@source:`` dotted ``expr``).

    Upload size is capped by ``api.elastic_converter_max_upload_bytes`` (reject with 413 and
    ``upload_too_large`` when exceeded). Override with ``DFE_ENGINE_API_ELASTIC_CONVERTER_*``.
    """
    api_s = request.app.state.settings.api
    max_bytes = api_s.elastic_converter_max_upload_bytes
    slack = api_s.elastic_converter_content_length_slack_bytes
    chunk_sz = api_s.elastic_converter_read_chunk_size
    refuse_declared_oversize(
        request,
        limit=max_bytes + slack,
        code="upload_too_large",
        message=f"Request body exceeds maximum upload size ({max_bytes} bytes) for this endpoint",
    )

    try:
        raw = await _read_upload_capped(file, max_bytes=max_bytes, read_chunk_size=chunk_sz)
    except ProblemError:
        raise
    except Exception as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="upload_read_error"
        ) from exc
    try:
        return ElasticSchemaService.template_json_to_columns(raw)
    except ElasticSchemaConversionError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="elastic_convert_error"
        ) from exc


def _readable_source(request: Request, user: CurrentUser, registry: SourceReg, name: str) -> Source:
    """The named source, behind the source routes' org fence, or 404."""
    require_source_readable(request, user, registry, name)
    try:
        return registry.get_source(name)
    except SourceNotFoundError:
        raise ProblemError(404, f"Source {name!r} not found", code="not_found") from None


@router.get(
    "/{source_name}/columns",
    response_model=SourceSchemaColumnsResponse,
)
def get_schema_columns(
    source_name: str,
    request: Request,
    user: CurrentUser,
    registry: SourceReg,
    schema_registry: SchemaReg,
    query: ListParams,
    version: str | None = Query(
        None,
        description="Source version id (defaults to deployed_version)",
    ),
    _auth: None = Depends(require_own_org_action(scopes_dict["source_read"])),
) -> SourceSchemaColumnsResponse:
    """Get composed schema columns for a source version (profile + meta/derived/additional)."""
    from dfe_engine.schema.schema_builder_v2 import (
        SchemaBuildError,
        SchemaBuilderV2,
        inherited_builder_kwargs,
    )
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.source.type_registry import TypeRegistry

    source = _readable_source(request, user, registry, source_name)
    version_id = version or source.runtime_version_id()
    if version_id not in source.versions:
        raise ProblemError(
            404, f"Version '{version_id}' not found for source '{source_name}'", code="not_found"
        )

    snap = source.versions[version_id]
    if not SchemaBuilderV2.version_snapshot_has_schema_files(snap):
        raise no_schema_error(source_name, version_id)

    settings = ttl_settings(request, request.app.state.settings)
    builder = SchemaBuilderV2(
        TypeRegistry.default(),
        schemas_base_dir=settings.schemas.schemas_dir or None,
        derived_base_dir=derived_reference_root(settings),
        **inherited_builder_kwargs(settings),
    )
    try:
        columns = builder.load_columns_for_source_version(source, source_version=version_id)
    except (SchemaBuildError, SchemaLoadError) as exc:
        raise ProblemError(400, str(exc), code="schema_error") from exc

    all_columns = [_composed_column_to_api(col) for col in columns]
    page = paginate(all_columns, query, bound={"version": version})
    return SourceSchemaColumnsResponse(
        resource_type=_meta_schema_resource_type(
            schema_registry,
            meta_schema_ref=snap.effective_schema().meta_schema,
        ),
        **dict(page),
    )


@router.post("/{source_name}/build", response_model=SchemaBuildResult)
def build_schema(
    source_name: str,
    request: Request,
    user: CurrentUser,
    registry: SourceReg,
    version: str | None = Query(
        None,
        description="Source version id (defaults to deployed_version)",
    ),
    _auth: None = Depends(require_action(scopes_dict["config_write"])),
) -> SchemaBuildResult:
    """Build complete schema (DDL) from a source version snapshot.

    Runs the v2 YAML -> DDL pipeline and returns the generated DDL
    without executing it against ClickHouse.
    """
    from dfe_engine.schema.schema_builder_v2 import (
        SchemaBuildError,
        SchemaBuilderV2,
        inherited_builder_kwargs,
    )
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.source.type_registry import TypeRegistry

    source = _readable_source(request, user, registry, source_name)

    version_id = version or source.runtime_version_id()
    if version_id not in source.versions:
        raise ProblemError(
            404, f"Version '{version_id}' not found for source '{source_name}'", code="not_found"
        )

    snap = source.versions[version_id]
    if not SchemaBuilderV2.version_snapshot_has_schema_files(snap):
        raise no_schema_error(source_name, version_id)

    settings = ttl_settings(request, request.app.state.settings)
    builder = SchemaBuilderV2(
        TypeRegistry.default(),
        schemas_base_dir=settings.schemas.schemas_dir or None,
        derived_base_dir=derived_reference_root(settings),
        field_map_registry=get_field_map_registry_optional(),
        **inherited_builder_kwargs(settings),
    )
    try:
        result = builder.build_for_source_version(source, source_version=version_id)
    except (SchemaBuildError, SchemaLoadError) as exc:
        raise ProblemError(400, str(exc), code="build_error") from exc

    columns = [_composed_column_to_api(col) for col in result.columns]

    ddl = None
    if result.create_table_ddl:
        ddl = DDLResult(
            source_name=source_name,
            create_table=result.create_table_ddl,
            views={k: v for k, v in (result.view_ddls or {}).items()},
        )

    audit_resource_change(user.user_id, "schema", source_name, "executed")
    return SchemaBuildResult(
        source_name=source_name,
        version=version_id,
        columns=columns,
        ddl=ddl,
    )


# -- JSON field promotion ------------------------------------


def _resolve_meta_schema(rel, source_name, schema_registry):
    """Resolve a meta-schema reference: (canonical path, MetaSchema, current columns).

    Raises:
        ProblemError: 404 when the referenced meta-schema is missing.
    """
    from dfe_engine.schema.registry import SchemaNotFoundError, canonical_schema_path

    canonical = canonical_schema_path(rel.removesuffix(".yaml"))
    try:
        meta = schema_registry.get_schema(canonical)
    except SchemaNotFoundError:
        raise ProblemError(
            404, f"Meta-schema '{canonical}' not found for source '{source_name}'", code="not_found"
        ) from None
    return canonical, meta, meta.versions[meta.current].columns


def _resolve_promote_meta_schema(
    source,
    ver,
    schema_registry,
    *,
    schema_path: str | None = None,
):
    """Meta-schema for promote-field: source config or explicit ``schema_path`` in body."""
    configured = ver.effective_schema().meta_schema
    if schema_path and configured:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Source '{source.source}' already has meta_schema {configured!r}; "
            "do not set schema_path in the request body",
            code="schema_path_conflict",
        )
    rel = configured or schema_path
    if not rel:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Source '{source.source}' has no meta_schema configured; "
            "provide schema_path in the request body",
            code="no_meta_schema",
        )
    return _resolve_meta_schema(rel, source.source, schema_registry)


_DEFAULT_PROMOTE_HEADER_TYPE = "common-header/minimal"


def _header_for_promote_attach(snap, *, had_meta_schema: bool) -> SourceHeader:
    """Default ``common-header/minimal`` @ profile ``current`` on first meta-schema pin."""
    if had_meta_schema and snap.header is not None:
        return snap.header
    return SourceHeader(
        type=_DEFAULT_PROMOTE_HEADER_TYPE,
        version=current_profile_version(_DEFAULT_PROMOTE_HEADER_TYPE),
    )


def _fork_schema_path_for_source(source_name: str, canonical: str) -> str:
    """``{parent}/{source_name}_{schema_stem}`` fork path for core meta-schemas."""
    from dfe_engine.schema.registry import _schema_location, canonical_schema_path

    parent, stem = _schema_location(canonical)
    fork_stem = f"{source_name}_{stem}"
    rel = f"{parent}/{fork_stem}" if parent else fork_stem
    return canonical_schema_path(rel)


def _pinned_meta_schema_version(ver, meta: MetaSchema) -> str:
    pin = ver.effective_schema().meta_schema_version
    if pin and pin in meta.versions:
        return pin
    return meta.current


def _columns_for_meta_version(meta: MetaSchema, version_id: str):
    ver = meta.versions.get(version_id)
    if ver is None:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Meta-schema version {version_id!r} is not defined",
            code="validation_error",
        )
    return ver.columns


def _ensure_writable_meta_schema_for_promote(
    source,
    ver,
    canonical: str,
    meta: MetaSchema,
    columns,
    schema_registry,
) -> tuple[str, MetaSchema, list, dict[str, Any] | None]:
    """Use a per-source fork when promotion would mutate a ``resource_type: core`` schema.

    The last element is the document of a fork that does not exist yet, which the
    caller writes with its new version in one commit. It is None for a schema
    that is written in place.
    """
    if meta.resource_type != "core":
        return canonical, meta, columns, None

    from dfe_engine.core_resources.policy import schema_registry_path_is_core
    from dfe_engine.schema.registry import canonical_schema_path
    from dfe_engine.schema.schema_loader import SchemaLoadError
    from dfe_engine.schema.schema_manager import SchemaVersionError, fork_document

    fork_canonical = _fork_schema_path_for_source(source.source, canonical)
    pinned = _pinned_meta_schema_version(ver, meta)

    existing = schema_registry.find_schema_at_location(fork_canonical)
    if existing:
        fork_canonical = canonical_schema_path(existing)
        if schema_registry_path_is_core(fork_canonical, schema_registry):
            raise ProblemError(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"Fork schema {fork_canonical!r} is a core resource and cannot be modified",
                code="core_schema_fork",
            )
        fork_meta = schema_registry.get_schema(fork_canonical)
        fork_ver = _pinned_meta_schema_version(ver, fork_meta)
        return (
            fork_canonical,
            fork_meta,
            _columns_for_meta_version(fork_meta, fork_ver),
            None,
        )

    original = schema_registry.read_document(canonical)
    if original is None:
        raise ProblemError(404, f"Schema {canonical!r} not found", code="not_found")
    try:
        fork_doc = fork_document(
            original,
            source_version=pinned,
            summary=f"Cloned from {canonical} for source {source.source}",
            origin=canonical,
        )
    except (SchemaVersionError, SchemaLoadError) as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    fork_meta = MetaSchema.model_validate(fork_doc)
    fork_meta.path = fork_canonical
    fork_columns = _columns_for_meta_version(fork_meta, fork_meta.current)
    return fork_canonical, fork_meta, fork_columns, fork_doc


def _source_write_after_promote(
    source: Source,
    version_id: str,
    *,
    meta_schema: str,
    meta_schema_version: str,
    had_meta_schema: bool,
) -> SourceWriteRequest:
    """Build a source PUT body that pins the promoted meta-schema on ``version_id``."""
    snap = source.versions[version_id]
    schema_cfg = snap.effective_schema().model_copy(
        update={
            "meta_schema": meta_schema,
            "meta_schema_version": meta_schema_version,
        }
    )
    return SourceWriteRequest(
        state=source.state,
        display_name=source.display_name,
        description=source.description,
        match=snap.match,
        when=snap.when,
        header=_header_for_promote_attach(snap, had_meta_schema=had_meta_schema),
        schema_config=schema_cfg,
        transform=snap.transform,
        fetcher=snap.fetcher,
        external=snap.external,
        views=snap.views or None,
    )


def _dedicated_source_table_ready(
    source,
    version_id: str,
    *,
    ch: Any | None,
    db: str | None,
    table: str,
) -> bool:
    """Whether ``version_id`` is deployed and its ClickHouse table is present.

    Raises:
        ProblemError: 422 when ClickHouse could not be read.
    """
    if source.deployed_version != version_id:
        return False
    if ch is None or db is None:
        return True
    from dfe_engine.services.schema.json_promotion_service import clickhouse_table_exists

    try:
        return clickhouse_table_exists(ch, db, table)
    except SchemaApplyError as exc:
        raise _promotion_refused(exc, "discovery_failed", source.source) from exc


def _discovery_target(source, ver, schema_registry, *, version_id: str, ch=None, db=None):
    """Resolve where to discover a source version's ``_json`` paths.

    A version with a ``meta_schema`` owns its own table once that version is
    **deployed** and the table exists in ClickHouse. Until then (or when the
    table is missing), discovery and sampling use ``db.<landing>`` filtered by
    the version's match rule, or by ``_source`` for a fetcher or external origin. When ``ch``/``db`` are omitted and the version is
    deployed, a version with ``meta_schema`` targets ``db.<source>``.

    Returns:
        ``(target_table, match_rule_or_none, existing_columns)``. ``match_rule_or_none``
        is set when sampling/discovery runs on the landing table filtered by the
        version's match. Null when the dedicated source table is queried whole.

    Raises:
        ProblemError: 422 ``match_not_sampleable`` when the landing table would be
            read for a source selected by a CEL Fast ``when``, which no table filter
            expresses.
    """
    match_rule = ver.match
    landing = landing_table_name()
    target_table, columns = landing, []
    if ver.effective_schema().meta_schema:
        _canonical, meta, _ = _resolve_meta_schema(
            ver.effective_schema().meta_schema, source.source, schema_registry
        )
        pin = _pinned_meta_schema_version(ver, meta)
        columns = _columns_for_meta_version(meta, pin)
        if _dedicated_source_table_ready(source, version_id, ch=ch, db=db, table=source.table_name):
            return source.table_name, None, columns
    if ver.when is not None:
        raise _not_sampleable(source.source, "when")
    if ver.fetcher is not None or ver.external is not None:
        # No receiver match selects these records, so their source label does.
        label = ver.fetcher.landing_label(source.source) if ver.fetcher else source.source
        match_rule = SourceMatch(field="_source", value=label)
    return target_table, match_rule, columns


MATCH_NOT_SAMPLEABLE_MESSAGE = (
    "Preview is not available for nested or mixed groups, negated matches or CEL matches "
    "until the source is deployed and its own table can be read."
)
"""Shown as written: the landing-table filter takes one test or an any group of tests."""


def _not_sampleable(source_name: str, match: Literal["group", "negated", "when"]) -> ProblemError:
    """The 422 for a landing-table read no filter can hold to the source's records."""
    return ProblemError(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        MATCH_NOT_SAMPLEABLE_MESSAGE,
        code="match_not_sampleable",
        source=source_name,
        match=match,
    )


def _promotion_refused(exc: Exception, code: str, source_name: str) -> ProblemError:
    """The 422 for a JSON-path read: the engine's refusal as written, ClickHouse's text logged."""
    message = engine_message(
        exc,
        "ClickHouse could not read the source's JSON paths; the engine log has the reason",
        event="JSON path read failed",
        source=source_name,
    )
    return ProblemError(status.HTTP_422_UNPROCESSABLE_CONTENT, message, code=code)


def _held_read_refused(exc: Exception) -> ProblemError:
    """The 403 for a row read that cannot be held to the caller's orgs."""
    return ProblemError(status.HTTP_403_FORBIDDEN, str(exc), code="forbidden")


def _match_query_kwargs(match_rule, source_name: str) -> dict[str, Any]:
    """ClickHouse filter kwargs from a ``SourceMatch`` (or none for whole-table).

    A plain test gives ``match_field``, ``match_value`` and ``match_operator``. An any
    group of plain tests, none negated, gives ``match_any``: one ``(field, value,
    operator)`` per branch, which the filter ORs. Whole-table reads give no filter.

    Raises:
        ProblemError: 422 ``match_not_sampleable`` for a negated test or group, and
            for a nested or mixed group, which no one-filter form expresses.
    """
    if match_rule is None:
        return {
            "match_field": None,
            "match_value": None,
            "match_operator": "equals",
            "match_any": None,
        }
    if match_rule.is_test:
        if match_rule.negate:
            raise _not_sampleable(source_name, "negated")
        return {
            "match_field": match_rule.field,
            "match_value": match_rule.value if match_rule.operator != "exists" else None,
            "match_operator": match_rule.operator,
            "match_any": None,
        }
    if match_rule.all:
        raise _not_sampleable(source_name, "group")
    if match_rule.negate:
        raise _not_sampleable(source_name, "negated")
    tests: list[tuple[str, str | None, str]] = []
    for part in match_rule.any:
        if not part.is_test:
            raise _not_sampleable(source_name, "group")
        if part.negate:
            raise _not_sampleable(source_name, "negated")
        value = part.value if part.operator != "exists" else None
        tests.append((part.field or "", value, part.operator))
    return {
        "match_field": None,
        "match_value": None,
        "match_operator": "equals",
        "match_any": tests,
    }


def _resolve_source_version(source, version, source_name):
    """Resolve a source version snapshot (defaults to current).

    Raises:
        ProblemError: 404 when the requested version is not defined.
    """
    version_id = version or source.current
    try:
        return version_id, source.version(version_id)
    except ValueError:
        raise ProblemError(
            404, f"Version '{version_id}' not found for source '{source_name}'", code="not_found"
        ) from None


@router.get(
    "/{source_name}/json-paths",
    openapi_extra=scalo_extra(verb="json-paths"),
    response_model=JsonPathsResponse,
    dependencies=[Depends(require_own_org_action(scopes_dict["schema_read"]))],
)
def discover_json_paths(
    source_name: str,
    request: Request,
    user: CurrentUser,
    source_registry: SourceReg,
    schema_registry: SchemaReg,
    ch: ClickHouseClient,
    samples: int | None = Query(
        None, ge=1, le=100, description="Random distinct example values per path"
    ),
    stats: bool = Query(
        False, description="Include coverage_pct + distinct_count (expensive, opt-in)"
    ),
    paths: str | None = Query(
        None, description="Comma-separated paths to restrict discovery + sampling"
    ),
    version: str | None = Query(
        None, description="Source version to discover against (defaults to current)"
    ),
) -> JsonPathsResponse:
    """Discover JSON paths inside a source's ``_json`` column.

    Resolves the requested ``version`` (or the source's current version). If that
    version defines a ``meta_schema`` it uses ``db.<source>`` only after deploy;
    until then discovery runs on ``db.<landing>`` filtered by the version's
    match rule. Versions without ``meta_schema`` always use the landing table.

    Returns one record per path with observed types, a suggested column name,
    and whether the path is already promoted. ``?samples=N`` adds random
    distinct example values. ``?stats=true`` adds coverage + distinct counts.

    A caller without a platform grant holding ``schema:read`` reads only its own
    orgs' rows, as the sampler holds it, and a table it cannot be held on is 403.
    """
    from dfe_engine.services.schema.json_promotion_service import (
        JSON_COLUMN,
        JsonPromotionError,
        JsonPromotionScopeError,
        discover_paths,
        json_column_path,
    )

    source = _readable_source(request, user, source_registry, source_name)
    _version_id, ver = _resolve_source_version(source, version, source_name)
    clickhouse = request.app.state.settings.clickhouse
    db = clickhouse.effective_data_database
    target_table, match_rule, columns = _discovery_target(
        source,
        ver,
        schema_registry,
        version_id=_version_id,
        ch=ch,
        db=db,
    )
    match_kw = _match_query_kwargs(match_rule, source.source)

    path_filter = [p.strip() for p in paths.split(",") if p.strip()] if paths else None

    try:
        discovered = discover_paths(
            ch,
            db=db,
            source=target_table,
            existing_columns=columns,
            paths=path_filter,
            samples=samples,
            stats=stats,
            org_ids=held_tenant_ids(request, user, scopes_dict["schema_read"]),
            **match_kw,
        )
    except JsonPromotionScopeError as exc:
        raise _held_read_refused(exc) from exc
    except JsonPromotionError as exc:
        raise _promotion_refused(exc, "discovery_failed", source_name) from exc

    return JsonPathsResponse(
        source_name=source_name,
        version=_version_id,
        table=f"{db}.{target_table}",
        json_column=JSON_COLUMN,
        paths=[
            JsonPathInfo(
                path=d.path,
                types=d.types,
                is_consistent=d.is_consistent,
                promoted_to=d.promoted_to,
                column=DraftColumn(
                    name=d.suggested_column_name,
                    type=d.column_type or "json",
                    attribute=d.column_attributes,
                    expr=d.column_expr,
                    comment=f"Promoted from {json_column_path(d.path)}",
                    field_type=PROMOTED_FIELD_TYPE,
                ),
                coverage_pct=d.coverage_pct,
                distinct_count=d.distinct_count,
                samples=d.samples,
            )
            for d in discovered
        ],
    )


@router.get(
    "/{source_name}/sample-rows",
    openapi_extra=scalo_extra(verb="sample-rows", mcp=McpHints(tool="dfe_sources_sample_rows")),
    response_model=SampleRowsResponse,
    dependencies=[Depends(require_own_org_action(scopes_dict["schema_read"]))],
)
def sample_source_rows(
    source_name: str,
    request: Request,
    user: CurrentUser,
    source_registry: SourceReg,
    schema_registry: SchemaReg,
    ch: ClickHouseClient,
    limit: int = Query(10, ge=1, le=100, description="Number of random rows to sample"),
    version: str | None = Query(
        None, description="Source version to sample against (defaults to current)"
    ),
) -> SampleRowsResponse:
    """Return a few random rows of a source's real data, to see what its fields hold.

    ``table`` names the table they came from: the source's own once its version is
    deployed, else the landing table, filtered by the source's match rule.

    A caller without ``schema:read`` across the whole deployment gets only its own
    orgs' rows, and 403 on a table that can't be split by org.
    """
    from dfe_engine.services.schema.json_promotion_service import (
        JsonPromotionError,
        JsonPromotionScopeError,
        list_promoted_json_fields,
        sample_rows,
    )

    source = _readable_source(request, user, source_registry, source_name)
    _version_id, ver = _resolve_source_version(source, version, source_name)
    clickhouse = request.app.state.settings.clickhouse
    db = clickhouse.effective_data_database
    target_table, match_rule, schema_columns = _discovery_target(
        source,
        ver,
        schema_registry,
        version_id=_version_id,
        ch=ch,
        db=db,
    )
    match_kw = _match_query_kwargs(match_rule, source.source)

    try:
        columns, rows = sample_rows(
            ch,
            db=db,
            source=target_table,
            limit=limit,
            org_ids=held_tenant_ids(request, user, scopes_dict["schema_read"]),
            **match_kw,
        )
    except JsonPromotionScopeError as exc:
        raise _held_read_refused(exc) from exc
    except JsonPromotionError as exc:
        raise _promotion_refused(exc, "sample_failed", source_name) from exc

    promoted = [
        SampleRowsResponse.PromotedJsonField(**item)
        for item in list_promoted_json_fields(schema_columns)
    ]

    match_any = match_kw["match_any"]
    return SampleRowsResponse(
        source_name=source_name,
        table=f"{db}.{target_table}",
        match_field=match_kw["match_field"],
        match_value=match_kw["match_value"],
        match_operator=(
            match_kw["match_operator"] if match_rule is not None and match_any is None else None
        ),
        match_any=[
            SampleRowsResponse.MatchTest(field=field, value=value, operator=operator)
            for field, value, operator in match_any or []
        ],
        columns=columns,
        rows=rows,
        promoted=promoted,
    )


@router.post(
    "/{source_name}/promote-field",
    response_model=PromoteFieldResponse,
    responses={
        409: {
            "description": (
                "The source is a core source the engine owns, such as the landing "
                "source main, whose columns no promotion may change (code conflict)"
            ),
        },
    },
    dependencies=[
        Depends(require_action(scopes_dict["schema_write"])),
        Depends(read_under_budget_on_dry_run),
    ],
)
def promote_field(
    source_name: str,
    body: PromoteFieldRequest,
    request: Request,
    response: Response,
    user: CurrentUser,
    source_registry: SourceReg,
    schema_registry: SchemaReg,
    ch: ClickHouseClient,
    dry_run: DryRun,
) -> PromoteFieldResponse:
    """Promote JSON path(s) into dedicated typed columns.

    Creates a new schema version on the source's meta-schema (or on ``schema_path``
    when the source has none), adding one column per path with an ``@source`` directive
    naming the bare record path, which is what dfe-loader reads to fill the column on
    the next ingest. Existing rows are not backfilled. Core meta-schemas are forked to
    ``{source_name}_{schema_stem}`` under the same parent path before promoting.
    ``?dry_run=true`` returns the proposed diff and DDL without forking core schemas,
    adding meta-schema versions, or updating the source. A core source, such as the
    landing source ``main``, is refused with 409 before any schema is resolved or
    written, dry run included. Its ``json-paths`` and ``sample-rows`` reads stay open.
    """
    from dfe_engine.schema.registry import SchemaValidationError
    from dfe_engine.schema.schema_manager import (
        SchemaVersionError,
        add_version_in,
        next_version_for_type,
    )
    from dfe_engine.services.schema.json_promotion_service import (
        JsonPromotionError,
        JsonPromotionScopeError,
        PromotionRequest,
        build_promotion_columns,
        discover_paths,
        promotion_preview_ddl,
    )
    from dfe_engine.source.type_registry import TypeRegistry

    source = _readable_source(request, user, source_registry, source_name)
    # Refused up front, not at the source write below: that write happens only after the
    # schema fork has been committed, so the registry's own refusal would leave the fork
    # behind and answer 500.
    if source.resource_type == "core":
        raise ProblemError(
            409,
            f"{CORE_RESOURCE_MUTATION_MESSAGE}: cannot promote a field on source "
            f"{source_name!r}, which the engine owns.",
            code="conflict",
        )

    _version_id, ver = _resolve_source_version(source, None, source_name)
    had_meta_schema = bool(ver.effective_schema().meta_schema)
    canonical, meta, columns = _resolve_promote_meta_schema(
        source, ver, schema_registry, schema_path=body.schema_path
    )

    is_batch = isinstance(body.json_path, list)
    raw_paths = body.json_path if is_batch else [body.json_path]
    requests = [
        PromotionRequest(
            json_path=p,
            column_name=None if is_batch else body.column_name,
            data_type=body.data_type,
            use_case=body.use_case,
        )
        for p in raw_paths
    ]

    clickhouse = request.app.state.settings.clickhouse
    db = clickhouse.effective_data_database
    target_table, match_rule, _ = _discovery_target(
        source,
        ver,
        schema_registry,
        version_id=_version_id,
        ch=ch,
        db=db,
    )
    match_kw = _match_query_kwargs(match_rule, source.source)

    # Discover ClickHouse types only when a request relies on auto-derivation.
    path_types: dict[str, list[str]] = {}
    if any(r.data_type is None for r in requests):
        try:
            discovered = discover_paths(
                ch,
                db=db,
                source=target_table,
                existing_columns=columns,
                paths=[r.json_path for r in requests],
                org_ids=held_tenant_ids(request, user, scopes_dict["schema_write"]),
                **match_kw,
            )
        except JsonPromotionScopeError as exc:
            raise _held_read_refused(exc) from exc
        except JsonPromotionError as exc:
            raise _promotion_refused(exc, "discovery_failed", source_name) from exc
        path_types = {d.path: d.types for d in discovered}

    outcomes = build_promotion_columns(
        columns,
        requests,
        type_registry=TypeRegistry.default(),
        path_types=path_types,
    )
    results = [
        PromoteResult(
            json_path=o.json_path,
            status=cast('Literal["ok", "error"]', o.status),
            column_name=o.column_name,
            data_type=o.data_type,
            use_case=o.use_case,
            copy_cel=o.copy_cel,
            error=o.error,
        )
        for o in outcomes
    ]
    new_columns = [o.column for o in outcomes if o.status == "ok" and o.column is not None]
    has_error = any(o.status == "error" for o in outcomes)
    preview_only = dry_run

    if preview_only:
        diff = SchemaDiff(
            new_columns=[_draft_column(c) for c in new_columns],
            ddl=promotion_preview_ddl(source.table_name, new_columns, db=db),
            copy_directives=[c.expr for c in new_columns if c.expr],
        )
        return PromoteFieldResponse(
            source_name=source_name, schema_version=None, results=results, diff=diff
        )

    if body.atomic and has_error:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Atomic promotion aborted: one or more paths failed",
            code="promotion_failed",
            results=[r.model_dump() for r in results],
        )

    if not new_columns:
        return PromoteFieldResponse(source_name=source_name, schema_version=None, results=results)

    canonical, meta, columns, fork_doc = _ensure_writable_meta_schema_for_promote(
        source, ver, canonical, meta, columns, schema_registry
    )

    merged = [col.to_yaml_dict() for col in columns]
    merged.extend(
        MetaSchemaColumn(
            name=c.name,
            type=c.type,
            attribute=(c.attribute or None),
            use_case=c.use_case,
            expr=c.expr,
            comment=c.comment,
            field_type=c.field_type,
        ).to_yaml_dict()
        for c in new_columns
    )

    new_ver = next_version_for_type(meta.current, "addition")
    review = ReviewRouting()
    # Checked before the schema is written, so a refused source leaves no schema version behind.
    try:
        source_write = _source_write_after_promote(
            source,
            _version_id,
            meta_schema=canonical,
            meta_schema_version=new_ver,
            had_meta_schema=had_meta_schema,
        )
        source_registry.validate_source(apply_source_write_update(source, source_write))
    except (SourceValidationError, ValueError) as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc

    def add_promoted_version(doc: dict[str, Any]) -> None:
        add_version_in(
            doc,
            new_ver,
            merged,
            origin=canonical,
            type="addition",
            summary=f"Promote {len(new_columns)} JSON field(s) to columns",
            set_current=True,
        )

    # A new fork is written once, carrying the promoted version, so a review branch holds the whole schema.
    try:
        if schema_registry.schema_version_exists(canonical, new_ver):
            raise SchemaVersionError(f"Version '{new_ver}' already exists")
        if fork_doc is not None:
            add_promoted_version(fork_doc)
            schema_registry.write_document(
                canonical,
                fork_doc,
                message=f"schema: fork {canonical} for source {source_name}",
                created_by=user.user_id,
                routing=review,
            )
        else:
            schema_registry.edit_schema(
                canonical,
                add_promoted_version,
                message=f"schema: promote fields into {canonical} {new_ver}",
                created_by=user.user_id,
                routing=review,
            )
    except (SchemaVersionError, SchemaValidationError) as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc
    audit_resource_change(
        user.user_id,
        "meta_schema",
        canonical,
        "created" if fork_doc is not None else "updated",
        routing_audit_detail(review),
    )

    try:
        source_registry.update_source_from_write(
            source_name,
            source_write,
            created_by=user.user_id,
            description=f"source: attach {canonical} {new_ver} after field promote",
            routing=review,
        )
    except SourceValidationError as exc:
        raise ProblemError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc), code="validation_error"
        ) from exc
    audit_resource_change(
        user.user_id, "source", source_name, "updated", routing_audit_detail(review)
    )
    set_review_headers(response, review_required=review.review_required, pr_url=review.first_pr_url)

    return PromoteFieldResponse(source_name=source_name, schema_version=new_ver, results=results)
