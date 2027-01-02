"""Source model: Pydantic models for the Source top-level data entity.

A Source represents a data stream entering the DFE platform (e.g. filebeat,
syslog, crowdstrike_edr). It contains identity, schema, naming-standard views,
and optional fetcher/transform configuration.

See docs/data-plane/source.md for the full specification.

Usage:
    from dfe_engine.source.models import Source, SchemaColumn

    source = Source.model_validate(yaml_data)
    source_dict = source.model_dump(mode="json")
"""

import hashlib
import json
import re
from collections.abc import Iterable
from datetime import date
from functools import cache, lru_cache
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    computed_field,
    field_validator,
    model_serializer,
    model_validator,
)
from scalo.api import ListQuery, Page, paginate

from dfe_engine.api.conventions import PathTree
from dfe_engine.clickhouse.function_guard import (
    CallNotPermittedError,
    refuse_calls_outside_the_row,
    refuse_more_than_a_declaration,
    refuse_more_than_a_value,
)
from dfe_engine.core_resources.yaml_resource_type import ResourceType
from dfe_engine.masking import (
    CREDENTIAL_MAP,
    CREDENTIAL_REFERENCE_PREFIXES,
    credential_name,
    words,
)
from dfe_engine.orgs.models import ORG_NAME_PATTERN, TENANT_ID_PATTERN
from dfe_engine.schema_cache import reseed_clears
from dfe_engine.source.engine_registry import EngineRegistry, InvalidEngineError
from dfe_engine.source.type_registry import (
    LOWCARDINALITY_ATTRIBUTE,
    MAX_COLUMN_TEXT_LENGTH,
    Cardinality,
    current_use_case,
    fold_cardinality,
)
from dfe_engine.transport import SourceTransport

# _source naming: a Kubernetes DNS-1123 label that starts with a letter. A
# source-bound app's instance name IS the source name, so this charset must stay
# a subset of ``appmgmt.instances._INSTANCE_RE`` -- hyphens, never underscores. ``\Z``,
# not ``$``: ``$`` also matches before a trailing newline.
_SOURCE_PATTERN = re.compile(r"^[a-z]([a-z0-9-]*[a-z0-9])?\Z")

# The instance label caps at 40 characters, and the source name has to fit one.
_SOURCE_MAX_LENGTH = 40


# A naming standard names a field-map directory and the suffix of a view.
# ``\Z``, not ``$``: ``$`` also matches before a trailing newline.
STANDARD_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*\Z")


def validate_source_name(name: str) -> str:
    """Return *name* if it is a legal ``_source`` label, else raise.

    The single definition of the rule. Anything else holding a source label --
    a field map's ``source``, a rule's ``source`` -- validates through here, so
    the two ends can never drift into accepting different names for one thing.
    """
    if len(name) > _SOURCE_MAX_LENGTH:
        raise ValueError(
            f"Source name {name!r} exceeds max length of {_SOURCE_MAX_LENGTH}: a "
            "source-bound app deploys an instance named for its source, and a "
            "Kubernetes label cannot be longer than that"
        )
    if not _SOURCE_PATTERN.match(name):
        hint = (
            " (use '-' instead of '_')"
            if "_" in name
            else " (lowercase alphanumeric and '-', starting with a letter, ending alphanumeric)"
        )
        raise ValueError(
            f"Source name {name!r} must be a Kubernetes DNS-1123 label starting with a "
            f"letter{hint}: a source-bound app such as a transform or a fetcher is "
            "deployed as one instance per source, named for the source, so the name "
            "becomes an Argo Application and a set of Kubernetes object names"
        )
    return name


SourceMatchOperator = Literal[
    "equals",
    "exists",
    "includes",
    "starts_with",
    "ends_with",
    "not_equals",
    "always",
]

# Operators that compare nothing, so ``match.value`` carries no operand.
OPERATORS_WITHOUT_OPERAND = frozenset({"exists", "always"})

RULELESS_OPERATORS = frozenset({"always"})
"""Operators the receiver honours WITHOUT a rule.

``always`` is the default flow: an unmatched record already goes to the
receiver's ``default_source``, so a rule matching everything would shadow every
rule after it. Reserved for the ``default`` source.
"""

MATCH_NESTING_LIMIT = 4
"""How deep ``all`` and ``any`` groups may nest inside one match."""

COMPAT_PROFILE_ID_PATTERN = r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$"
"""A compatibility profile id: dfe-schemas ``compat-profiles/profile.schema.json`` ``$defs.name``."""

COMPAT_PROFILE_ID_MAX_LENGTH = 63

SEMVER_PATTERN = r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"

# Tri-state source lifecycle:
# - active   - schema materialised + receiver redirect + transform all ON.
# - dormant  - schema RETAINED (pre-positioned), redirect + transform OFF.
# - disabled - all off, table retained.
SourceState = Literal["active", "dormant", "disabled"]


def state_from_enabled(enabled: bool) -> SourceState:
    """The tri-state a legacy boolean maps to (True -> active, False -> disabled)."""
    return "active" if enabled else "disabled"


@reseed_clears
@cache
def engine_registry() -> EngineRegistry:
    """The permitted-engine registry, loaded on first use rather than at import."""
    return EngineRegistry.default()


# ---------------------------------------------------------------------------
# Schema Column (used in meta_schema, derived_schema, additional_fields)
# ---------------------------------------------------------------------------

# The ``_field_type`` of a column promoted out of ``_json``.
PROMOTED_FIELD_TYPE = "promoted"


class SchemaColumn(BaseModel):
    """A single column in a schema definition.

    See docs/data-plane/schema.md for the column model:
    type + attribute + use_case + expr + comment
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., description="Column name")
    type: str = Field(..., description="Primitive type (string, integer, etc.)")
    attribute: list[str] = Field(
        default_factory=list,
        description="Storage attributes (nullable, not_null, materialized, alias)",
    )
    cardinality: Cardinality | None = Field(
        default=None,
        description=(
            "How many distinct values the column holds: low, high or unknown. "
            "'low' is what adds the LowCardinality wrapper and what lets "
            "exact_match emit set(0) rather than a bloom filter. Absent means "
            "unknown, which is the honest answer where nothing was measured."
        ),
    )
    use_case: str | None = Field(
        default=None,
        description=(
            "The question the column is asked (dimension, exact_match, range, "
            "word_search, etc.). The vocabulary is the type registry's, in "
            "dfe-schemas registries/types.yaml"
        ),
    )
    default: str | None = Field(
        default=None,
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description="DEFAULT expression",
    )
    order: int | None = Field(
        default=None,
        description="Position in ORDER BY / PRIMARY KEY",
    )
    expr: str | None = Field(
        default=None,
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description="DFE directive (@source, @computed, @generated)",
    )
    comment: str | None = Field(
        default=None,
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description="Human-readable column description",
    )
    field_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("_field_type", "field_type"),
        serialization_alias="_field_type",
        description="Column classification (e.g. base); stored as _field_type in YAML",
    )
    ch_override: str | None = Field(
        default=None,
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description="Exact ClickHouse type -- bypasses primitive mapping",
    )
    codec: str | None = Field(
        default=None,
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description="Explicit CODEC contents, such as Delta(8), ZSTD(1) - required to set a codec with ch_override",
    )
    max_dynamic_paths: int | None = Field(
        default=None,
        ge=1,
        description=(
            "JSON columns only: how many paths are stored as typed sub-columns. "
            "Paths beyond it spill into a slower shared map. Renders as "
            "JSON(max_dynamic_paths=N); ClickHouse's own default is 1024."
        ),
    )
    index: str | None = Field(
        default=None,
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description=(
            "Exact index TYPE and GRANULARITY, emitted verbatim after the index "
            "name and column -- for a shape the use_case template cannot express. "
            "Wins over use_case, which still drives type validation."
        ),
    )

    @field_validator("attribute", mode="before")
    @classmethod
    def _coerce_attribute(cls, v: Any) -> list[str]:
        """Accept a single string as a one-element list."""
        if isinstance(v, str):
            return [v]
        if v is None:
            return []
        # Anything else is left for the list check, since a TypeError here isn't a ValidationError.
        return list(v) if isinstance(v, Iterable) else v

    @field_validator("use_case", mode="before")
    @classmethod
    def _adopt_current_use_case(cls, v: Any) -> Any:
        """Read a schema stored under the retired vocabulary, and serialise it current."""
        return current_use_case(v)

    @model_validator(mode="after")
    def _refuse_a_contradicted_cardinality(self) -> SchemaColumn:
        """Declaring the retired attribute against the cardinality is refused.

        Resolving it quietly would put the disagreement back that one field
        exists to remove.
        """
        contradicted = self.cardinality not in (None, "low")
        if contradicted and LOWCARDINALITY_ATTRIBUTE in self.attribute:
            raise ValueError(
                f"column {self.name!r}: cardinality {self.cardinality!r} contradicts the "
                f"{LOWCARDINALITY_ATTRIBUTE} attribute; drop the attribute"
            )
        return self

    @property
    def declared_cardinality(self) -> str:
        """How many distinct values the column holds: low, high or unknown.

        The retired ``lowcardinality`` attribute still reads as ``low``, so the
        storage wrapper and the exact_match index read one answer rather than
        two nothing keeps in agreement.
        """
        return fold_cardinality(self.cardinality, self.attribute)

    def validate_against_registry(self, registry: Any) -> list[str]:
        """Validate this column against a TypeRegistry.

        Returns a list of error messages (empty if valid).
        """
        errors: list[str] = []

        if self.cardinality:
            try:
                registry.validate_cardinality(self.cardinality)
            except Exception as e:
                errors.append(f"Column {self.name!r}: {e}")

        if self.type not in registry.primitives and not self.ch_override:
            errors.append(f"Column {self.name!r}: unknown primitive {self.type!r}")
            return errors  # Can't validate further

        # Validate use_case<->primitive
        if self.use_case:
            try:
                registry.validate_use_case(self.type, self.use_case)
            except Exception as e:
                errors.append(f"Column {self.name!r}: {e}")

        # Validate attribute<->primitive
        for attr in self.attribute:
            try:
                registry.validate_attribute(self.type, attr)
            except Exception as e:
                errors.append(f"Column {self.name!r}: {e}")

        if self.ch_override:
            try:
                registry.validate_ch_override(self.ch_override)
            except Exception as e:
                errors.append(f"Column {self.name!r}: {e}")

        errors.extend(self.ddl_text_errors())

        return errors

    def ddl_text_errors(self) -> list[str]:
        """Why the text this column puts in its DDL as written may not be rendered.

        A codec, an index and a ``ch_override`` are each names with literal arguments.
        A DEFAULT, MATERIALIZED or ALIAS expression is evaluated by ClickHouse on
        every insert or read of the column, so a call reading outside the row or
        posting it to another service fires on the data path, not on one query. An
        enum with no ``ch_override`` holds its values there, so it may be a list.
        """
        errors: list[str] = []
        for field in ("default", "ch_override", "codec", "index"):
            text = getattr(self, field)
            if not text:
                continue
            subject = f"The {field} for column {self.name!r}"
            try:
                if field == "default":
                    values = self.type == "enum" and not self.ch_override
                    refuse_calls_outside_the_row(text, subject=subject)
                    refuse_more_than_a_value(text, subject=subject, a_list=values)
                else:
                    refuse_more_than_a_declaration(
                        text,
                        subject=subject,
                        a_list=field == "codec",
                        granularity=field == "index",
                    )
            except CallNotPermittedError as exc:
                errors.append(str(exc))
        return errors


# ---------------------------------------------------------------------------
# Source Sub-Models
# ---------------------------------------------------------------------------


# Header an unauthored source inherits, until a deploy-repo override replaces it.
# SourceHeader, the table-defaults resolver and ClickHouseSettings all read these.
DEFAULT_HEADER_TYPE = "timeseries"


@reseed_clears
@cache
def inherited_header_version() -> str:
    """The version of the default header an unauthored source inherits.

    The ``current`` marker of that profile in dfe-schemas, so a new header version
    reaches new sources with the dfe-schemas release that ships it.
    """
    from dfe_engine.schema.schema_loader import current_profile_version

    return current_profile_version(DEFAULT_HEADER_TYPE)


class SourceHeader(BaseModel):
    """Common schema header configuration."""

    # Must name a file in dfe-schemas common-header/. Nothing normalises it.
    type: str = Field(
        default=DEFAULT_HEADER_TYPE,
        description="Profile name (timeseries, minimal, passthrough)",
    )
    version: str = Field(
        default_factory=inherited_header_version,
        description="Common header version (semver); the profile's current version when omitted",
    )


class SourceMatch(BaseModel):
    """How the receiver recognises this source's records: one test, or all or any of several.

    A test compares one ``field`` with an ``operator``. ``all`` holds when every
    part does and ``any`` when at least one does. Each part is a match of its
    own, so groups nest, and ``negate`` inverts the test or group it sits on.
    """

    # One schema for request and response, which the pruning serializer would otherwise split.
    # The nesting limit is published so the console reads it instead of restating it.
    model_config = ConfigDict(
        json_schema_mode_override="validation",
        json_schema_extra={"x-dfe-max-nesting": MATCH_NESTING_LIMIT},
    )

    field: str | None = Field(
        default=None,
        description=(
            "Field a test reads: a dotted path into the record as it arrives "
            "(e.g. 'tags.collector.type', or a bare '_source'). The receiver "
            "matches the JSON payload, not a ClickHouse column, so a '_json.' "
            "prefix would be read as a first segment no record has. Absent on a "
            "group"
        ),
    )
    operator: SourceMatchOperator | None = Field(
        default=None,
        description=(
            "How a test compares ``field`` to ``value``: equals (the default for a "
            "test), exists, includes, starts_with, ends_with, not_equals, always. "
            "``always`` matches every record and is reserved for the ``default`` "
            "source. Absent on a group"
        ),
        json_schema_extra={"x-dfe-reserved-values": list(sorted(RULELESS_OPERATORS))},
    )
    value: str = Field(
        default="",
        description="Operand for the operator (not used by ``exists`` or ``always``)",
    )
    negate: bool = Field(default=False, description="Invert this test or group")
    all: list[SourceMatch] = Field(
        default_factory=list, description="A group that holds when every part holds"
    )
    any: list[SourceMatch] = Field(
        default_factory=list, description="A group that holds when at least one part holds"
    )

    @model_validator(mode="before")
    @classmethod
    def _equals_by_default(cls, data: Any) -> Any:
        """A test that names no operator compares with ``equals``, as a single match always has."""
        if (
            isinstance(data, dict)
            and data.get("field") is not None
            and data.get("operator") is None
        ):
            return {**data, "operator": "equals"}
        return data

    @model_validator(mode="after")
    def _one_shape(self) -> SourceMatch:
        if self.all and self.any:
            raise ValueError("a match takes all or any, not both: nest one group inside the other")
        if self.all or self.any:
            stray = [key for key in ("field", "operator") if getattr(self, key) is not None]
            if self.value:
                stray.append("value")
            if stray:
                raise ValueError(f"{', '.join(stray)} do not apply beside all or any")
            if any(part.has_always() for part in self.parts):
                raise ValueError(
                    "'always' matches every record, so it stands alone, never in a group"
                )
            if self.depth() > MATCH_NESTING_LIMIT:
                raise ValueError(f"a match nests at most {MATCH_NESTING_LIMIT} groups deep")
            return self
        if self.field is None:
            raise ValueError("a match tests a field, or groups tests under all or any")
        if self.operator == "always" and self.negate:
            raise ValueError("'always' cannot be negated: it would match no record")
        if self.operator in OPERATORS_WITHOUT_OPERAND:
            return self
        if not self.value.strip():
            raise ValueError(f"match.value is required when operator is {self.operator!r}")
        return self

    @property
    def is_test(self) -> bool:
        """Whether this is one test on a field rather than a group."""
        return not (self.all or self.any)

    @property
    def parts(self) -> list[SourceMatch]:
        """A group's parts, empty for a test."""
        return self.all or self.any

    def depth(self) -> int:
        """How many groups nest here: 0 for a test."""
        if self.is_test:
            return 0
        return 1 + max(part.depth() for part in self.parts)

    def has_always(self) -> bool:
        """Whether an ``always`` test sits anywhere in this match."""
        if self.is_test:
            return self.operator == "always"
        return any(part.has_always() for part in self.parts)

    def shares_a_test(self, other: SourceMatch) -> bool:
        """Whether one alternative of this match is also one of *other*'s."""
        mine, theirs = self.any or [self], other.any or [other]
        return not (self.negate or other.negate) and any(test in theirs for test in mine)

    def describe(self) -> str:
        """The match as one line of text, for a report or a console card."""
        if self.is_test:
            if self.operator in OPERATORS_WITHOUT_OPERAND:
                text = "always" if self.operator == "always" else f"{self.field} exists"
            else:
                text = f"{self.field} {self.operator} {self.value}"
        else:
            joiner = " and " if self.all else " or "
            text = "(" + joiner.join(part.describe() for part in self.parts) + ")"
        return f"not {text}" if self.negate else text

    @model_serializer(mode="wrap")
    def _shape_only(self, handler: SerializerFunctionWrapHandler):
        return _shape_of(handler(self))


def _shape_of(match: Any) -> Any:
    """A dumped match without the keys its shape leaves at their defaults.

    A test keeps ``field``, ``operator`` and ``value`` as it always has, so a
    single-condition match reads and stores exactly as before groups existed.
    """
    if not isinstance(match, dict):
        return match
    pruned = {key: value for key, value in match.items() if value is not None}
    for key in ("all", "any"):
        if not pruned.get(key):
            pruned.pop(key, None)
    if not pruned.get("negate"):
        pruned.pop("negate", None)
    if ("all" in pruned or "any" in pruned) and not pruned.get("value"):
        pruned.pop("value", None)
    return pruned


class CompatBinding(BaseModel):
    """One compatibility profile bound to a source, or to every source by default."""

    model_config = ConfigDict(extra="forbid")

    profile: str = Field(
        pattern=COMPAT_PROFILE_ID_PATTERN,
        max_length=COMPAT_PROFILE_ID_MAX_LENGTH,
        description="The profile's id, e.g. dfe-legacy-2x",
    )
    version: str | None = Field(
        default=None,
        pattern=SEMVER_PATTERN,
        description="The profile version bound. Unset follows the profile's current",
    )
    opt_in: list[str] = Field(
        default_factory=list,
        description="Rows the profile leaves off until a binding turns them on, by row id",
    )

    @field_validator("opt_in")
    @classmethod
    def _opt_in_once(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("opt_in names a row twice")
        return v


def _bound_once(bindings: list[CompatBinding] | None) -> list[CompatBinding] | None:
    """Refuse a binding list naming one profile twice."""
    if bindings is None:
        return None
    names = [binding.profile for binding in bindings]
    twice = sorted({name for name in names if names.count(name) > 1})
    if twice:
        raise ValueError(f"compatibility profile bound twice: {', '.join(twice)}")
    return bindings


def _aliases_well_formed(aliases: dict[str, list[str]]) -> dict[str, list[str]]:
    """Refuse an alias map naming a malformed profile id, an empty alias or one alias twice."""
    for profile, values in aliases.items():
        if len(profile) > COMPAT_PROFILE_ID_MAX_LENGTH or not re.match(
            COMPAT_PROFILE_ID_PATTERN, profile
        ):
            raise ValueError(f"aliases names {profile!r}, which is not a compatibility profile id")
        if any(not value.strip() for value in values):
            raise ValueError(f"aliases.{profile} holds an empty alias, which no record carries")
        if len(set(values)) != len(values):
            raise ValueError(f"aliases.{profile} lists an alias twice")
    return aliases


def _when_text(value: str | None) -> str | None:
    """Refuse a blank CEL Fast condition, which tests nothing."""
    if value is not None and not value.strip():
        raise ValueError("when is empty: give a CEL Fast condition, or use match")
    return value


_WhenText = Annotated[str | None, AfterValidator(_when_text)]
_Aliases = Annotated[dict[str, list[str]], AfterValidator(_aliases_well_formed)]
_Bindings = Annotated[list[CompatBinding] | None, AfterValidator(_bound_once)]


class SourceSchema(BaseModel):
    """Schema configuration for the source's ClickHouse table."""

    meta_schema: str | None = Field(
        default=None,
        description="Base field definitions (YAML file reference)",
    )
    meta_schema_version: str | None = Field(
        default=None,
        description="Meta schema version (semver)",
    )
    derived_schema: str | None = Field(
        default=None,
        description=(
            "Derived-schema registry path (e.g. derived/beats/filebeat_auth). It "
            "SELECTS from the meta schema: the table's columns become the names it "
            "lists, in its order, after the common header, then any column promoted "
            "out of _json since. It is not an override layer -- everything but the "
            "column's index and cardinality resolves from the base -- and it also carries the "
            "_json/_raw capture switches for this table"
        ),
    )
    derived_schema_version: str | None = Field(
        default=None,
        description=(
            "Derived schema version (semver). Unset follows the derived schema's "
            "own 'current', so publishing a new selection changes this table"
        ),
    )
    additional_fields: str | None = Field(
        default=None,
        description="Extra fields/indexes (optional YAML reference)",
    )
    ttl_days: int | None = Field(
        default=None,
        description=(
            "Data retention in days. Unset follows the deployment default; 0 keeps rows forever (no TTL)."
        ),
        ge=0,
    )
    engine: str = Field(
        default="",
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description=(
            "MergeTree-family engine VARIANT, optionally parameterised - e.g. "
            "MergeTree, ReplacingMergeTree, ReplacingMergeTree(version_col), "
            "SummingMergeTree(a, b). Declare the base variant only: the Replicated "
            "form every DFE table takes is added at DDL time, so do NOT "
            "prefix Replicated/Shared here. Empty (the default) means inherit the "
            "deployment default (clickhouse.default_engine, itself MergeTree "
            "unless overridden)."
        ),
    )

    @field_validator("engine")
    @classmethod
    def _validate_engine(cls, v: str) -> str:
        # Empty = inherit the deployment default (resolved at DDL-build time). Do
        # not gate it. Otherwise gate the VARIANT (the token before any "(") against
        # the single engine registry - the same allow-list the DDL generator uses,
        # so config and DDL cannot drift. Params inside the parens are the caller's.
        if not v:
            return v
        try:
            engine_registry().validate(v)
        except InvalidEngineError as e:
            raise ValueError(str(e)) from e
        return v


TransformMode = Literal["agent", "agentless"]
"""Whether a transform runs the one program ``variant`` names, or detects the program per event."""

DetectUnmatched = Literal["passthrough", "fallback", "stop"]
"""What an agentless transform does with an event no detector claims."""

EXTERNAL_ENGINE = "external"
"""The transform engine a pipeline the customer runs takes, in place of a catalogued app.

The engine deploys nothing for it. The pipeline reads the source's landing topic
in :func:`external_consumer_group` and writes the transformed topic.
"""

EXTERNAL_GROUP_PREFIX = "dfe-external-"


def external_consumer_group(source_name: str) -> str:
    """The consumer group a customer's pipeline reads a source's landing topic in.

    Fixed rather than chosen, because the engine reads that group's lag and
    checks it is idle before deleting a topic the pipeline wrote.
    """
    return f"{EXTERNAL_GROUP_PREFIX}{source_name}"


def _credential_reference(value: str | None) -> str | None:
    """*value* when it is a reference to a secret, never the secret itself.

    The source is committed to git and returned on every read, so a literal
    credential here would be published to everyone who can read the source.
    """
    if value is None:
        return None
    reference = value.strip()
    if not reference:
        return None
    if not reference.startswith(CREDENTIAL_REFERENCE_PREFIXES):
        raise ValueError(
            "credential_ref names where the pipeline's Kafka credential is kept, never the "
            f"credential itself: use one of {', '.join(CREDENTIAL_REFERENCE_PREFIXES)}"
        )
    return reference


_CREDENTIAL_REF_DESCRIPTION = (
    "Where the customer's pipeline keeps the Kafka principal it authenticates as, e.g. "
    "vault:kv/acme/kafka/vector. A reference only: the engine never reads, stores or "
    "mints the credential, and refuses a value that is not one of vault:, bao:, "
    "openbao:, env: or file:"
)


class TransformDetect(BaseModel):
    """How an agentless transform decides which source each event belongs to."""

    unmatched: DetectUnmatched = Field(
        default="passthrough",
        description=(
            "What happens to an event nothing matches. passthrough emits it with no "
            "transform and no per-source label, so the loader lands it in the table the "
            "sink topic names. fallback runs the fallback source's transform on it. stop "
            "sends it to the dead-letter topic and carries on with the others."
        ),
    )
    fallback: str = Field(
        default="",
        description=(
            "The registered source whose transform runs on an unmatched event, by registry "
            "name (e.g. filebeat.cisco_asa.default). Required when unmatched is fallback "
            "and refused otherwise."
        ),
    )
    candidates: list[str] = Field(
        default_factory=list,
        description=(
            "The registered sources detection may name, by registry name. Empty means "
            "every source the transform can detect."
        ),
    )

    @field_validator("fallback")
    @classmethod
    def _strip_fallback(cls, v: str) -> str:
        return v.strip()

    @field_validator("candidates")
    @classmethod
    def _validate_candidates(cls, v: list[str]) -> list[str]:
        names = [name.strip() for name in v]
        if any(not name for name in names):
            raise ValueError("a candidate is a registry source name and cannot be blank")
        if len(set(names)) != len(names):
            raise ValueError("a candidate is listed twice")
        return names

    @model_validator(mode="after")
    def _fallback_iff_unmatched_is_fallback(self) -> TransformDetect:
        if self.unmatched == "fallback" and not self.fallback:
            raise ValueError("fallback is required when unmatched is fallback")
        if self.unmatched != "fallback" and self.fallback:
            raise ValueError(
                f"fallback is set but unmatched is {self.unmatched!r}, so it would never run"
            )
        return self


class ExternalPipeline(BaseModel):
    """What a pipeline the customer runs is held to, as an origin or as a transform.

    The pipeline writes ``_org_id`` and ``_source`` itself and nothing checks them on
    the way in, so the loader holds its topic to these: a value outside the lists is
    replaced with the source's own org or name and counted, never rejected.
    """

    credential_ref: str | None = Field(
        default=None,
        description=_CREDENTIAL_REF_DESCRIPTION,
        json_schema_extra={"x-dfe-reference-prefixes": list(CREDENTIAL_REFERENCE_PREFIXES)},
    )
    org: str | None = Field(
        default=None,
        pattern=ORG_NAME_PATTERN,
        description=(
            "The registered org the pipeline's records belong to. Unset is your org, or the "
            "unassigned tenant while none is named. "
            "A record carrying any other _org_id lands here, unless allowed_org_ids lists it"
        ),
    )
    allowed_org_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Further tenant ids a record may keep in _org_id, for a provider whose pipeline "
            "carries its own customers' records. Empty keeps every record in org"
        ),
    )
    allowed_sources: list[str] = Field(
        default_factory=list,
        description=(
            "Further source names a record may keep in _source, which sends it to that "
            "source's table. Empty keeps every record in this source's table"
        ),
    )

    @field_validator("credential_ref")
    @classmethod
    def _validate_credential_ref(cls, v: str | None) -> str | None:
        return _credential_reference(v)

    @field_validator("allowed_org_ids")
    @classmethod
    def _validate_allowed_org_ids(cls, v: list[str]) -> list[str]:
        for tenant in v:
            if re.fullmatch(TENANT_ID_PATTERN, tenant) is None:
                raise ValueError(
                    f"allowed_org_ids holds {tenant!r}, which is not a tenant id: no commas, "
                    "control characters or surrounding space"
                )
        return _listed_once(v, "allowed_org_ids")

    @field_validator("allowed_sources")
    @classmethod
    def _validate_allowed_sources(cls, v: list[str]) -> list[str]:
        for name in v:
            validate_source_name(name)
        return _listed_once(v, "allowed_sources")

    def holds_pipeline_settings(self) -> bool:
        """Whether any field here is set, which only an external pipeline may do."""
        return bool(self.credential_ref or self.org or self.allowed_org_ids or self.allowed_sources)


def _listed_once(values: list[str], field: str) -> list[str]:
    """*values* when none repeats, so a duplicate reads as the typo it usually is."""
    repeated = sorted({value for value in values if values.count(value) > 1})
    if repeated:
        raise ValueError(f"{field} lists {', '.join(repeated)} more than once")
    return values


SOURCE_CONF_MAX_BYTES = 16 * 1024
"""The most a transform's ``conf`` may serialise to, the cap dfe-transform-elastic holds it to."""

SOURCE_CONF_MAX_DEPTH = 16
"""How deep a transform's ``conf`` may nest, the top-level map counting as 1."""

_SOURCE_CONF_SECRET_NAMES = frozenset({"secret", "password", "token", "api_key", "client_secret"})
_SOURCE_CONF_SECRET_REFERENCE = re.compile(r"(?:file|env):\S")


def _check_source_conf(conf: dict[str, Any]) -> None:
    """Refuse a ``conf`` that is too big, nests too deep or names a credential.

    ``conf`` is written in plain text into the transform's config, so a key that names a
    secret takes only a reference, and only at the top level, as the app's own check does.

    Raises:
        ValueError: Naming the offending key path, size or depth.
    """
    if not conf:
        return
    try:
        text = json.dumps(conf, separators=(",", ":"), ensure_ascii=False)
    except TypeError as exc:
        # Pydantic reports a ValueError as a validation error and lets a TypeError through.
        raise ValueError(f"conf holds a value JSON can't write: {exc}") from exc
    size = len(text.encode("utf-8"))
    if size > SOURCE_CONF_MAX_BYTES:
        raise ValueError(f"conf is {size} bytes, over the {SOURCE_CONF_MAX_BYTES} byte limit")
    _check_conf_value(conf, "conf", 1)


def _check_conf_value(value: Any, path: str, level: int) -> None:
    if isinstance(value, dict):
        if level > SOURCE_CONF_MAX_DEPTH:
            raise ValueError(f"{path} nests deeper than {SOURCE_CONF_MAX_DEPTH} levels")
        for key, item in value.items():
            key_path = f"{path}.{key}"
            if str(key).lower() in _SOURCE_CONF_SECRET_NAMES and not (
                level == 1 and isinstance(item, str) and _SOURCE_CONF_SECRET_REFERENCE.match(item)
            ):
                raise ValueError(
                    f"{key_path} names a secret, and conf is written into the transform's config "
                    "in plain text. Give a reference, file:PATH or env:NAME, at the top level"
                )
            _check_conf_value(item, key_path, level + 1)
    elif isinstance(value, list):
        if level > SOURCE_CONF_MAX_DEPTH:
            raise ValueError(f"{path} nests deeper than {SOURCE_CONF_MAX_DEPTH} levels")
        for at, item in enumerate(value):
            _check_conf_value(item, f"{path}[{at}]", level + 1)


class SourceTransform(ExternalPipeline):
    """Transform stage configuration: a catalogued transform app, or the customer's own pipeline.

    The :class:`ExternalPipeline` fields are read only for ``external`` and refused otherwise.
    """

    engine: str = Field(
        ...,
        description=(
            "Transform engine - a catalogued transform app by engine name (e.g. vrl, "
            "vector), or external for a pipeline the customer runs on the bus"
        ),
    )
    variant: str | None = Field(
        default=None,
        description=(
            "The compiled-in program this instance runs, where the app offers a "
            "catalogue of them (dfe-transform-elastic selects one by source.name). "
            "None for an app whose program is the authored files it is given"
        ),
    )
    mode: TransformMode | None = Field(
        default=None,
        description=(
            "agent runs the one program variant names. agentless detects the source of each "
            "event instead, takes no variant, and stamps each event with its detected "
            "source's label so the loader routes it per event. Unset leaves the app's own "
            "default, agent. Only an app whose manifest declares a mode_path takes it."
        ),
    )
    detect: TransformDetect | None = Field(
        default=None,
        description=(
            "How an agentless transform detects each event's source and what it does with "
            "one it cannot place. Read only when mode is agentless. Unset leaves the app's "
            "own defaults."
        ),
    )
    conf: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Settings the transform's program reads for this source, written as the "
            "integration documents them (dfe-transform-elastic sets them as _conf on each "
            "event: tz_offset, tz_map and the like). A plain map of at most 16 KiB. A key "
            "named secret, password, token, api_key or client_secret is taken only at the top "
            "level, holding a reference, file:PATH or env:NAME. "
            "Only an app whose manifest declares a conf_path takes it."
        ),
    )
    config_file: str | None = Field(default=None, description="Path to engine-specific config")
    env: dict[str, str] = Field(default_factory=dict, description="Per-transform ENV overrides")
    files: list[str] = Field(default_factory=list, description="Enrichment files (CSV, MMDB)")

    @field_validator("engine")
    @classmethod
    def _validate_engine(cls, v: str) -> str:
        if v == EXTERNAL_ENGINE:
            return v
        # The catalogue (dfe-infra apps.yaml) is the only list of transform apps
        # that exist, so the accepted engines are read from it, never written here.
        # Imported at call time: appmgmt's package init reaches this module through
        # appmgmt.routing -> dfe_engine.source, so a top-level import is a cycle.
        from dfe_engine.appmgmt.catalogue import transform_engines

        valid = transform_engines() | {EXTERNAL_ENGINE}
        if v not in valid:
            raise ValueError(f"Invalid transform engine {v!r}. Valid: {', '.join(sorted(valid))}")
        return v

    @property
    def is_external(self) -> bool:
        """Whether the customer's own pipeline runs this stage, so the engine deploys nothing."""
        return self.engine == EXTERNAL_ENGINE

    @model_validator(mode="after")
    def _external_takes_no_app_settings(self) -> SourceTransform:
        # Every one of these configures an app the engine deploys, and for external it deploys none.
        if not self.is_external:
            if self.holds_pipeline_settings():
                raise ValueError(
                    "credential_ref, org, allowed_org_ids and allowed_sources belong to an "
                    f"external transform: the engine deploys {self.engine!r} itself"
                )
            return self
        given = [
            name
            for name, value in (
                ("variant", self.variant),
                ("mode", self.mode),
                ("detect", self.detect),
                ("conf", self.conf),
                ("config_file", self.config_file),
                ("env", self.env),
                ("files", self.files),
            )
            if value
        ]
        if given:
            raise ValueError(
                f"an external transform is the customer's own pipeline, which the engine "
                f"neither deploys nor configures, so it takes no {', '.join(given)}"
            )
        return self

    @field_validator("conf")
    @classmethod
    def _validate_conf(cls, v: dict[str, Any]) -> dict[str, Any]:
        _check_source_conf(v)
        return v

    @model_validator(mode="after")
    def _validate_conf_target(self) -> SourceTransform:
        if not self.conf or self.is_external:
            return self
        # Imported at call time for the cycle _validate_engine describes.
        from dfe_engine.appmgmt.catalogue import APP_CATALOGUE, transform_service

        app = APP_CATALOGUE.get(transform_service(self.engine))
        if not (app and app.conf_path):
            raise ValueError(f"transform engine {self.engine!r} takes no conf")
        return self

    @model_validator(mode="after")
    def _validate_mode_and_detect(self) -> SourceTransform:
        if self.mode is None and self.detect is None:
            return self
        # Imported at call time for the cycle _validate_engine describes.
        from dfe_engine.appmgmt.catalogue import APP_CATALOGUE, transform_service

        app = APP_CATALOGUE.get(transform_service(self.engine))
        if self.mode is not None and not (app and app.mode_path):
            raise ValueError(f"transform engine {self.engine!r} has no agent or agentless mode")
        if self.detect is not None and not (app and app.detect_path):
            raise ValueError(f"transform engine {self.engine!r} detects no source per event")
        if self.detect is not None and self.mode != "agentless":
            raise ValueError("transform.detect is read only when transform.mode is agentless")
        if self.mode == "agentless" and self.variant:
            raise ValueError(
                "an agentless transform detects its source per event, so it takes no variant"
            )
        return self


SourceOrigin = Literal["receiver", "fetcher", "external"]
"""How a source's data enters the platform.

``receiver``: the always-present receiver pool identifies it by ``match``.
``fetcher``: one dfe-fetcher deployment, named for the source, polls it in.
``external``: the customer's own pipeline writes the landing topic, past the receiver.

A source can have NO origin, and then it is None. That is the catch-all table the loader writes to when it has nowhere else to send a record: those records came in through a receiver or a fetcher like any other, so naming either would be false, and the table does not select them.
"""

CatalogueIntake = Literal[
    "beats",
    "receiver",
    "fetcher",
    "hyperi_agent",
    "edge_integration_linux",
    "edge_integration_macos",
    "windows_event",
]
"""How a catalogue entry's data reaches the platform.

``windows_event`` is a Windows event as Fluent Bit, NXLog or an OpenTelemetry Collector sends it.
"""

CATALOGUE_INTAKE_DESCRIPTION = (
    "The one intake selected for that catalogue entry, null when the source takes every intake "
    f"the entry lists. One of {', '.join(get_args(CatalogueIntake))}"
)

# Literal takes no constant, so DEFAULT_LANDING_LABEL is restated here and tested.
FetcherTopic = Literal["own", "main"]


@reseed_clears
@lru_cache(maxsize=1)
def _topic_policy():
    """The declared Kafka naming rule, read from dfe-schemas.

    One definition, shared with scalo-rs, which derives the same names on the
    consumer side -- two implementations of the rule is two answers about which
    topic a message is on.
    """
    from dfe_schemas.topics import load_topic_policy

    from dfe_engine.schema.plan import core_schemas_root

    return load_topic_policy(root=core_schemas_root())


# Resolved on first access rather than at import: the schema package reaches back
# into this module, so reading the policy here at import time is a cycle.
_POLICY_ATTRS = {
    "TOPIC_LAND_SUFFIX": "land_suffix",
    "TOPIC_LOAD_SUFFIX": "load_suffix",
    "DEFAULT_LANDING_LABEL": "default_landing_label",
}


def __getattr__(name: str) -> Any:
    field = _POLICY_ATTRS.get(name)
    if field is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(_topic_policy(), field)


def landing_topic(source_name: str) -> str:
    """The topic a source's records arrive on, before any transform."""
    return _topic_policy().landing_topic(source_name)


def transformed_topic(source_name: str) -> str:
    """The topic a source's transform writes, and the loader then reads."""
    return _topic_policy().transformed_topic(source_name)


def manifest_max_message_bytes() -> int:
    """The ``max.message.bytes`` the dfe-schemas topic manifest gives every DFE topic."""
    return int(_topic_policy().defaults["max_message_bytes"])


def manifest_replication_factor() -> int:
    """The replication factor the dfe-schemas topic manifest gives a landing topic."""
    return int(_topic_policy().defaults["landing"]["replication_factor"])


def manifest_state_topic(name: str, *, brokers: int) -> tuple[int, int, dict[str, str]]:
    """The partitions, replication factor and configs the manifest declares for state topic *name*."""
    declared = _topic_policy().spec("state", name, broker_count=brokers)
    return declared.partitions, declared.replication_factor, dict(declared.config)


def manifest_topic_shape(name: str, *, tiered_storage: bool) -> tuple[int, dict[str, str]] | None:
    """The partitions and configs the manifest declares for topic *name*, or None for any other."""
    for declared in _topic_policy().bootstrap_specs(kafka_tiered_storage=tiered_storage):
        if declared.name == name:
            return declared.partitions, dict(declared.config)
    return None


SOURCE_LABEL_FIELD = "_source"
"""The field every producer stamps with the label a record belongs to.

The receiver, the fetcher and each transform all read and write it, so a rule
that tests which source a record is has this as its field.
"""

# DEFAULT_LANDING_LABEL, TOPIC_LAND_SUFFIX and TOPIC_LOAD_SUFFIX resolve through
# the module __getattr__ above, from topics/kafka.yaml in dfe-schemas.
#
# The label is the ``_source`` every producer stamps when no rule matches, and it
# is also the reserved name of the engine-owned landing source, which carries no
# match rule at all: an unmatched record already reaches that table through the
# receiver's default_source and the loader's default_table, so a rule would only
# shadow every rule after it.

# Keys the engine sets on the compiled fetcher stanza. A source may not carry them.
_FETCHER_ENGINE_KEYS = frozenset({"enabled", "topic", "topic_per_dump_unit"})

# Contact details the logger masks are personal data, not secrets, so a source may commit them.
_PERSONAL_WORDS = frozenset({"email", "phone"})

# dfe-fetcher's GCP-family sources hold the PATH to a key file here. Under `auth` it is the key.
_KEY_FILE_PATH = ("service", "account", "key")


def _is_credential_key(key: str, parent: str = "") -> bool:
    """Whether a literal under ``key``, in the mapping named ``parent``, is a credential.

    The source YAML is committed to git, so a value under such a key must be a reference
    the fetcher resolves at runtime. :func:`~dfe_engine.masking.credential_name` decides,
    less a contact detail and a GCP key-file path.
    """
    parts = words(key)
    if not credential_name(key, parent) or parts[-1] in _PERSONAL_WORDS:
        return False
    return parts != _KEY_FILE_PATH or words(parent)[-1:] == ("auth",)


def _literal(value: Any) -> bool:
    """Whether ``value`` is text that is not a reference the fetcher resolves."""
    return isinstance(value, str) and not value.startswith(CREDENTIAL_REFERENCE_PREFIXES)


def _find_plaintext_credential(value: Any, path: str = "", parent: str = "") -> str | None:
    """The dot-path of the first credential-shaped key holding a literal, else None.

    ``parent`` is the name of the mapping ``value`` is, which qualifies a bare ``key``
    in it. A list's entries are judged on their own fields: dfe-fetcher's
    ``auth.credentials`` placements name credentials in a ``value`` and hold none. A
    mapping named :data:`~dfe_engine.masking.CREDENTIAL_MAP` and nothing more holds a
    credential under every name. ``oauth2_client_credentials`` holds settings.
    """
    if isinstance(value, dict):
        by_name = words(parent) == CREDENTIAL_MAP
        for key, inner in value.items():
            here = f"{path}.{key}" if path else str(key)
            if _literal(inner) and (by_name or _is_credential_key(str(key), parent)):
                return here
            found = _find_plaintext_credential(inner, here, str(key))
            if found:
                return found
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            found = _find_plaintext_credential(inner, f"{path}[{index}]")
            if found:
                return found
    return None


class FetcherRoute(BaseModel):
    """One fetched record family this fetcher hands to a DIFFERENT source's landing.

    A fetcher polls one upstream but can pull several record shapes off it. A route
    sends the ones that match somewhere other than the owning source's landing, so
    they get that source's table and transform instead.
    """

    match: SourceMatch = Field(
        ...,
        description=(
            "Which fetched records take this route: one test of a field equalling a "
            "value, which is all dfe-fetcher's routes compare"
        ),
    )
    source: str = Field(..., description="The source whose landing the matched records go to")

    @field_validator("source")
    @classmethod
    def _validate_source(cls, v: str) -> str:
        return validate_source_name(v)

    @field_validator("match")
    @classmethod
    def _one_field_test(cls, v: SourceMatch) -> SourceMatch:
        # dfe-fetcher's OutputRoute carries one match_field and one match_value.
        if not v.is_test or v.negate:
            raise ValueError("a fetcher route matches one field on one value: no group or negate")
        return v


class SourceFetcher(BaseModel):
    """Fetcher-based origin: one dfe-fetcher deployment, named for the source.

    ``config`` is the fetcher's own per-type stanza, carried verbatim into the
    deployed instance under ``config.sources.<source_type>``, one level deeper
    under the source's name for a family the app manifest declares keyed. The
    engine owns ``enabled`` and ``topic`` on that stanza: ``topic`` selects
    whether records land on the source's own topic (and table) or on the shared
    ``main`` landing. It also sets ``topic_per_dump_unit`` false on a keyed family's
    stanza, so a dump unit lands on that topic rather than on ``<topic>-<unit>``.
    """

    source_type: str = Field(
        ...,
        description=(
            "A dfe-fetcher source family (aws, okta, crates_io, ...); the deployed app "
            "manifest lists the accepted values"
        ),
    )
    topic: FetcherTopic = Field(
        default="own",
        description=(
            "own: records land on this source's topic and table; main: they land on "
            "the shared main topic and table"
        ),
    )
    config: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The fetcher's per-type stanza (services, connections, interval_secs, "
            "filter, credential references, ...). Credentials must be vault:, bao:, "
            "openbao:, env: or file: references"
        ),
    )
    routes: list[FetcherRoute] = Field(
        default_factory=list,
        description=(
            "Send matching fetched records to another source's landing instead of "
            "this one's. The named source must exist, which is checked when the "
            "fetcher instance is compiled, not here"
        ),
    )
    org: str | None = Field(
        default=None,
        pattern=ORG_NAME_PATTERN,
        description=(
            "The registered org every fetched record belongs to: the fetcher stamps its "
            "first tenant id as _org_id. Unset is your org, or the unassigned tenant while "
            "none is named"
        ),
    )

    @field_validator("source_type")
    @classmethod
    def _validate_source_type(cls, v: str) -> str:
        # The manifest (dfe-infra apps.yaml) lists the fetcher's source families.
        # A manifest that declares none leaves the value unchecked. Imported at call
        # time: appmgmt reaches this module through appmgmt.routing -> dfe_engine.source.
        from dfe_engine.appmgmt.catalogue import source_types

        valid = source_types()
        if valid and v not in valid:
            raise ValueError(
                f"Unknown fetcher source_type {v!r}. Valid: {', '.join(sorted(valid))}"
            )
        return v

    @field_validator("config")
    @classmethod
    def _validate_config(cls, v: dict[str, Any]) -> dict[str, Any]:
        owned = _FETCHER_ENGINE_KEYS.intersection(v)
        if owned:
            raise ValueError(
                f"fetcher.config may not set {', '.join(sorted(owned))}: the engine derives "
                "them from the source"
            )
        plaintext = _find_plaintext_credential(v)
        if plaintext:
            raise ValueError(
                f"fetcher.config.{plaintext} holds a literal credential; the source is "
                "committed to git, so use one of "
                f"{', '.join(CREDENTIAL_REFERENCE_PREFIXES)}"
            )
        return v

    def landing_label(self, source_name: str) -> str:
        """The ``_source`` label and topic stem this source's records carry."""
        return source_name if self.topic == "own" else _topic_policy().default_landing_label


class SourceExternal(ExternalPipeline):
    """External origin: the customer's own pipeline produces to this source's landing topic.

    Nothing the engine runs selects these records, so there is no match and no
    fetcher. The engine creates the topic and the loader reads it like any other.
    """


class FieldTarget(BaseModel):
    """What a standard field reads, where a column name alone can't say it.

    A view takes ``column`` when its table has it, else the ``json_path`` inside
    ``_json``, else leaves the field out.
    """

    model_config = ConfigDict(extra="forbid")

    column: str | None = Field(default=None, description="A column on the source's table")
    json_path: str | None = Field(
        default=None,
        description="A dotted path inside _json (e.g. 'EventID', 'process.command_line'), or one "
        "item of a list of text, counted from 0 ('process.args[1]')",
    )
    type: str | None = Field(
        default=None,
        max_length=MAX_COLUMN_TEXT_LENGTH,
        description="ClickHouse type the value is read as",
    )

    @model_validator(mode="after")
    def _reads_something(self) -> FieldTarget:
        if not (self.column or self.json_path):
            raise ValueError("a field target needs 'column', 'json_path' or both")
        return self


# Plain aliases, so the API spec shows the types and not their names.
def _blank_is_unset(value: str | None) -> str | None:
    return value if value and value.strip() else None


# A blank facet would match no rule, and an unset one matches any.
_Facet = Annotated[str | None, AfterValidator(_blank_is_unset)]
_LogSourceField = Annotated[str, Field(min_length=1, pattern=r"\S")]
_LogSourceValue = str | int | bool
_LogSourceValues = _LogSourceValue | Annotated[list[_LogSourceValue], Field(min_length=1)]


def _log_source_rules(schema: dict[str, Any]) -> None:
    """Say in the schema what the validators check: a facet, and no blank field name."""
    schema["anyOf"] = [
        {"required": [facet], "properties": {facet: {"type": "string", "minLength": 1}}}
        for facet in ("category", "service")
    ]
    schema["properties"]["where"]["items"]["propertyNames"] = {"minLength": 1, "pattern": r"\S"}


class LogSource(BaseModel):
    """Which of a source's events one Sigma log source means.

    ``where`` lists alternatives, each a map of field to one value or a list of them. An
    event matches when every field of any one alternative does. No alternative at all
    means every event.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_extra=_log_source_rules)

    category: _Facet = Field(default=None, description="Sigma logsource category")
    service: _Facet = Field(default=None, description="Sigma logsource service")
    where: list[Annotated[dict[_LogSourceField, _LogSourceValues], Field(min_length=1)]] = Field(
        description=(
            "Alternatives, each field -> a value or a list of values, in the naming standard's "
            "field names. Empty means every event"
        )
    )

    @model_validator(mode="after")
    def _names_a_log_source(self) -> LogSource:
        if not (self.category or self.service):
            raise ValueError("a log source entry needs 'category', 'service' or both")
        return self


class SourceView(BaseModel):
    """A naming-standard view this source exposes (sigma, ecs, cim, ocsf).

    Collapses the former ``mapping_standards`` + ``sigma`` + ``field_mappings``
    trio into one generic entry per standard. Inline ``custom_mappings`` WIN
    over the registry ``field_map`` when both are present.
    """

    standard: str | None = Field(
        default=None,
        description=(
            "Naming standard: one the field-map registry holds a map for. Unset follows "
            "the deployment's fieldmap.default_standard"
        ),
    )
    field_map: str | None = Field(
        default=None,
        description="FieldMap registry path for this view (optional)",
    )
    custom_mappings: dict[str, str | FieldTarget] = Field(
        default_factory=dict,
        description=(
            "Inline per-source field overrides, each a column name or a field target; "
            "wins over the registry field_map"
        ),
    )
    include_source_columns: bool = Field(
        default=True, description="Also SELECT * (keep the table's own columns in the view)"
    )
    # Sigma-only: which log source rules this source takes. When set,
    # a rule goes to this source only if its category/service
    # also match. None matches ANY (so a bare-taxonomy source keeps the
    # product-only behaviour). Ignored for non-sigma standards.
    taxonomy: str | None = Field(
        default=None, description="Sigma logsource product this source serves (sigma views only)"
    )
    category: _Facet = Field(
        default=None,
        description=(
            "Sigma logsource category this source serves (None = any). A source declaring one "
            "holds that category's events alone"
        ),
    )
    service: _Facet = Field(
        default=None,
        description=(
            "Sigma logsource service this source serves (None = any). A source declaring one "
            "holds that service's events alone"
        ),
    )
    log_sources: list[LogSource] = Field(
        default_factory=list,
        description=(
            "Which events each Sigma log source means here, added to the naming standard's "
            "entries or replacing them (sigma views only)"
        ),
    )
    rule_standard: str | None = Field(
        default=None,
        description=(
            "Naming standard this source's fields follow, which a Sigma rule's fields are renamed "
            "to (sigma views only). Unset follows the deployment's fieldmap.default_standard"
        ),
    )

    @field_validator("standard", "rule_standard")
    @classmethod
    def _validate_standard(cls, v: str | None) -> str | None:
        if v is None:
            return None
        normalized = v.lower()
        if not STANDARD_NAME_PATTERN.match(normalized):
            raise ValueError(f"View standard {v!r} must match [a-z][a-z0-9_]*")
        return normalized

    @model_validator(mode="after")
    def _overrides_name_their_standard(self) -> SourceView:
        # Both are written in one standard's field names, which a change of default would not move.
        if self.standard is None and (self.field_map or self.custom_mappings):
            raise ValueError("a view with field_map or custom_mappings must name its standard")
        return self


_DEFAULT_SOURCE_VERSION = "1.0.0"
_FORBIDDEN_WRITE_KEYS = frozenset(
    {"versions", "current", "deployed_version", "date_time", "resource_type"}
)
# 2.1 keys removed by the views clean break. Rejected LOUDLY on write: with
# extra="ignore" a pre-2.2 client would otherwise get a 200 while its mapping
# config silently vanished.
_REMOVED_WRITE_KEYS = frozenset({"sigma", "mapping_standards", "field_mappings"})
_VERSIONED_KEYS = (
    "header",
    "schema",
    "schema_config",
    "views",
    "fetcher",
    "external",
    "match",
    "when",
    "transform",
    "transport",
    "archive",
    "aliases",
    "compat_profiles",
)

# ``variant``, ``mode`` and ``detect`` select which compiled-in program the
# transform runs on a record, and the external pipeline fields say where its
# credential is kept and which org and source labels it may keep. None changes the
# shape of the table records land in.
_TRANSFORM_KEYS_WITHOUT_TABLE_EFFECT = {
    "variant",
    "mode",
    "detect",
    "credential_ref",
    "org",
    "allowed_org_ids",
    "allowed_sources",
}

# Named alike on SourceWriteRequest and SourceVersion. An update omitting one keeps the stored value.
_INHERITED_ON_ABSENCE = (
    "header",
    "schema_config",
    "views",
    "transform",
    "transport",
    "archive",
    "aliases",
    "compat_profiles",
)

_ALIASES_DESCRIPTION = (
    "Per compatibility profile, the values its lookup rows map to this source, e.g. "
    "the DFE 2.x categories under dfe-legacy-2x. Read only while the source binds "
    "that profile"
)
_COMPAT_PROFILES_DESCRIPTION = (
    "The compatibility profiles bound to this source. Unset takes the deployment's "
    "list, and an empty list binds none"
)
_WHEN_DESCRIPTION = (
    "A CEL Fast condition the receiver tests each record with, in place of match. "
    "It is checked at save under the profile the receiver compiles it with"
)

_ONE_ORIGIN = (
    "a source is receiver-based (match or when), fetcher-based (fetcher) or written by "
    "the customer's own pipeline (external)"
)


def _refuse_two_external_pipelines(
    external: SourceExternal | None, transform: SourceTransform | None
) -> None:
    """Refuse the customer's pipeline as both the origin and the transform of one source.

    That is two pipelines on one topic pair, and the one writing the landing topic
    can transform before it writes.
    """
    if external is not None and transform is not None and transform.is_external:
        raise ValueError(
            "an external origin and an external transform on one source are two of the "
            "customer's pipelines on one topic pair: transform in the pipeline that writes "
            "the landing topic, or name a DFE transform"
        )


def _origins_declared(match: Any, when: Any, fetcher: Any, external: Any) -> int:
    """How many origins one source definition declares, match and when counting as one."""
    receives = match is not None or when is not None
    return sum((receives, fetcher is not None, external is not None))


class SourceVersion(BaseModel):
    """Versioned source configuration snapshot (schema, mappings, fetcher, etc.)."""

    model_config = ConfigDict(populate_by_name=True)

    date_time: str = Field(..., description="Version creation date (YYYY-MM-DD)")
    header: SourceHeader | None = Field(
        default=None,
        description="Common schema header configuration (optional; applied at DDL compose time)",
    )
    schema_config: SourceSchema | None = Field(
        default=None,
        description="Schema configuration (None when the version did not author one)",
        alias="schema",
    )
    views: list[SourceView] = Field(
        default_factory=list,
        description="Naming-standard views this version exposes (sigma, ecs, cim, ocsf)",
    )
    fetcher: SourceFetcher | None = Field(default=None, description="SaaS API fetcher (optional)")
    external: SourceExternal | None = Field(
        default=None,
        description="External origin: the customer's own pipeline writes the landing topic",
    )

    @field_validator("views")
    @classmethod
    def _views_one_per_standard(cls, v: list[SourceView]) -> list[SourceView]:
        # Duplicate standards would let view_for() (first wins) and the DDL
        # overlay (last wins) silently disagree - refuse them outright.
        seen: set[str | None] = set()
        for view in v:
            if view.standard in seen:
                raise ValueError(f"duplicate view for standard {view.standard!r}")
            seen.add(view.standard)
        return v

    match: SourceMatch | None = Field(
        default=None, description="Receiver match rule (receiver-based sources)"
    )
    when: _WhenText = Field(default=None, description=_WHEN_DESCRIPTION)
    aliases: _Aliases = Field(default_factory=dict, description=_ALIASES_DESCRIPTION)
    compat_profiles: _Bindings = Field(default=None, description=_COMPAT_PROFILES_DESCRIPTION)
    transform: SourceTransform | None = Field(
        default=None, description="Transform stage (optional)"
    )
    transport: SourceTransport | None = Field(
        default=None,
        description=(
            "How this source's stages hand records on: bus (a broker holds them) "
            "or direct (point to point). None takes the deployment default"
        ),
    )
    archive: bool = Field(
        default=False,
        description=(
            "Keep a copy of every record as it arrived, before any transform. On the "
            "bus the archiver reads the landing topic; on direct the receiver fans "
            "the record out to it beside the stage that loads it"
        ),
    )

    @model_validator(mode="after")
    def _at_most_one_origin(self) -> SourceVersion:
        # Declaring both is always wrong. Declaring NEITHER is legal only for a core source fronting the landing table, which the receiver reaches through default_source rather than through a rule -- so the exactly-one rule is enforced one level up, on Source, where resource_type is known.
        if self.match is not None and self.when is not None:
            raise ValueError("a receiver-based source takes match or when, not both")
        if _origins_declared(self.match, self.when, self.fetcher, self.external) > 1:
            raise ValueError(f"{_ONE_ORIGIN}: set one, not more")
        _refuse_two_external_pipelines(self.external, self.transform)
        return self

    @property
    def receives(self) -> bool:
        """Whether the receiver recognises this version's records by a match or a condition."""
        return self.match is not None or self.when is not None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def origin(self) -> SourceOrigin | None:
        """Which way this version's data enters the platform, or None when nothing selects it.

        Serialized on API responses (source detail ``versions`` and the single-version
        GET). Derived from ``match`` / ``when`` / ``fetcher``, never stored in YAML.
        """
        if self.fetcher is not None:
            return "fetcher"
        if self.external is not None:
            return "external"
        return "receiver" if self.receives else None

    def effective_header(self) -> SourceHeader:
        """Header for runtime/DDL resolution, defaulting the profile when unauthored."""
        return self.header or SourceHeader()

    def view_for(self, standard: str, *, default_standard: str = "") -> SourceView | None:
        """This version's view entry for *standard*, or None when not declared.

        A view naming no standard follows *default_standard*.
        """
        return next((v for v in self.views if (v.standard or default_standard) == standard), None)

    def effective_schema(self) -> SourceSchema:
        """Schema config for runtime/DDL resolution, defaulting to empty when unauthored."""
        return self.schema_config or SourceSchema()

    def to_yaml_dict(self) -> dict[str, Any]:
        """Serialize for YAML persistence under ``versions.<id>``."""
        # origin is derived for the API. Writing it back would duplicate match/fetcher.
        raw = self.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"origin"})
        # Prune empty per-view containers (e.g. custom_mappings: {}) for clean YAML.
        for view in raw.get("views") or []:
            if view.get("include_source_columns"):
                del view["include_source_columns"]
        for entry in [*(raw.get("views") or []), *(raw.get("compat_profiles") or [])]:
            for key in list(entry.keys()):
                if isinstance(entry[key], (dict, list)) and not entry[key]:
                    del entry[key]
        for key in list(raw.keys()):
            # An empty compat_profiles binds none, which absence would read as the default.
            if key != "compat_profiles" and isinstance(raw[key], (dict, list)) and not raw[key]:
                del raw[key]
        return raw


def _derive_deployed_version(
    *,
    existing_deployed: str | None,
    snapshot: SourceVersion,
    source_name: str,
    version_id: str,
) -> str | None:
    """Track version_id when records land on the shared table and no meta_schema owns one."""
    fetcher = snapshot.fetcher
    lands_on_main = (
        fetcher is not None
        and fetcher.landing_label(source_name=source_name) == _topic_policy().default_landing_label
    )
    if not (lands_on_main) or (snapshot.effective_schema().meta_schema):
        return existing_deployed
    return version_id


def semver_tuple(version_id: str) -> tuple[int, int, int] | None:
    """The ``(major, minor, patch)`` of an ``x.y.z`` version id, or None for any other text."""
    parts = str(version_id).strip().split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1]), int(parts[2])


def _next_major_semver(current: str) -> str:
    """Bump semver major (``1.2.3`` -> ``2.0.0``)."""
    parsed = semver_tuple(current)
    if parsed is None:
        raise ValueError(f"Version {current!r} is not semver (expected x.x.x)")
    return f"{parsed[0] + 1}.0.0"


def next_major_source_version(
    existing_version_ids: dict[str, SourceVersion] | dict[str, Any],
) -> str:
    """Return the next major semver after the highest existing source version id."""
    if not existing_version_ids:
        return _DEFAULT_SOURCE_VERSION

    best = _DEFAULT_SOURCE_VERSION
    best_tuple = (1, 0, 0)
    for vid in existing_version_ids:
        tup = semver_tuple(vid)
        if tup is None:
            raise ValueError(f"Existing source version id {vid!r} is not semver (expected x.x.x)")
        if tup > best_tuple:
            best_tuple = tup
            best = str(vid)

    return _next_major_semver(best)


class SourceWriteRequest(BaseModel):
    """Flat source definition for create/update API (no version tree).

    On update, an omitted ``header``, ``schema``, ``views``, ``transform``,
    ``transport``, ``archive``, ``aliases`` or ``compat_profiles`` keeps the stored
    value. ``null`` (or ``[]``, ``{}``, ``false``) clears it, and ``compat_profiles:
    null`` returns the source to the deployment's list.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    source: str | None = Field(
        default=None,
        description="Source name (_source label); required on create",
    )
    display_name: str | None = Field(default=None, description="Human-readable display name")
    description: str | None = Field(default=None, description="Source description")
    enabled: bool = Field(
        default=True,
        description="Compat boolean lifecycle (True -> active, False -> disabled); "
        "``state`` wins when both are sent",
    )
    state: SourceState | None = Field(
        default=None,
        description="Tri-state lifecycle (active | dormant | disabled); overrides ``enabled``",
    )
    match: SourceMatch | None = Field(
        default=None,
        description="Receiver match rule. One of match, when or fetcher is set",
    )
    when: _WhenText = Field(default=None, description=_WHEN_DESCRIPTION)
    aliases: _Aliases = Field(default_factory=dict, description=_ALIASES_DESCRIPTION)
    compat_profiles: _Bindings = Field(default=None, description=_COMPAT_PROFILES_DESCRIPTION)
    header: SourceHeader | None = Field(
        default=None,
        description="Common schema header configuration for this revision",
    )
    schema_config: SourceSchema | None = Field(
        default=None,
        description="Schema configuration for this revision",
        alias="schema",
    )
    transform: SourceTransform | None = Field(
        default=None, description="Transform stage (optional, top-level)"
    )
    fetcher: SourceFetcher | None = Field(
        default=None,
        description="Fetcher-based origin. One of match, when, fetcher or external is set",
    )
    external: SourceExternal | None = Field(
        default=None,
        description=(
            "External origin: the customer's own pipeline writes the landing topic. One of "
            "match, when, fetcher or external is set"
        ),
    )
    transport: SourceTransport | None = Field(
        default=None,
        description="bus or direct; null takes the deployment default",
    )
    archive: bool = Field(
        default=False,
        description="Keep the raw record as it arrived, on either transport",
    )
    from_catalogue_item: str | None = Field(
        default=None,
        description="Catalogue entry this source was created from; absent when written by hand",
    )
    from_catalogue_intake: CatalogueIntake | None = Field(
        default=None,
        description=CATALOGUE_INTAKE_DESCRIPTION,
    )
    views: list[SourceView] | None = Field(
        default=None,
        description="Naming-standard views for this revision (sigma, ecs, cim, ocsf)",
    )

    @model_validator(mode="after")
    def _exactly_one_origin(self) -> SourceWriteRequest:
        if self.match is not None and self.when is not None:
            raise ValueError("a receiver-based source takes match or when, not both")
        if _origins_declared(self.match, self.when, self.fetcher, self.external) != 1:
            raise ValueError(f"{_ONE_ORIGIN}: set exactly one")
        _refuse_two_external_pipelines(self.external, self.transform)
        return self

    @model_validator(mode="before")
    @classmethod
    def _reject_version_tree_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            forbidden = _FORBIDDEN_WRITE_KEYS.intersection(data.keys())
            if forbidden:
                names = ", ".join(sorted(forbidden))
                raise ValueError(f"Fields not allowed on write: {names}")
            removed = _REMOVED_WRITE_KEYS.intersection(data.keys())
            if removed:
                names = ", ".join(sorted(removed))
                raise ValueError(
                    f"Fields removed in 2.2: {names} - declare naming-standard "
                    f"views via the 'views' list instead"
                )
        return data

    def effective_state(self, current: SourceState = "active") -> SourceState:
        """The tri-state this write requests (``state`` wins over ``enabled``).

        When the body sent NEITHER field, keep *current* - a PUT that only
        edits e.g. the description must not silently re-activate a dormant
        or disabled source. Creates pass the default (active).
        """
        if self.state is not None:
            return self.state
        if "enabled" in self.model_fields_set:
            return state_from_enabled(self.enabled)
        return current

    def to_version_snapshot(self) -> SourceVersion:
        """Build a new immutable version entry from this write payload."""
        return SourceVersion(
            date_time=date.today().isoformat(),
            header=self.header,
            schema_config=self.schema_config or SourceSchema(),
            views=self.views or [],
            fetcher=self.fetcher,
            external=self.external,
            match=self.match,
            when=self.when,
            aliases=self.aliases,
            compat_profiles=self.compat_profiles,
            transform=self.transform,
            transport=self.transport,
            archive=self.archive,
        )


def source_from_write(write: SourceWriteRequest, *, source_name: str) -> Source:
    """Create a new Source with initial version ``1.0.0`` from a flat write body."""
    version_id = _DEFAULT_SOURCE_VERSION
    snapshot = write.to_version_snapshot()
    payload: dict[str, Any] = {
        "source": source_name,
        "display_name": write.display_name,
        "description": write.description,
        "state": write.effective_state(),
        "deployed_version": _derive_deployed_version(
            existing_deployed=None,
            snapshot=snapshot,
            source_name=source_name,
            version_id=version_id,
        ),
        "current": version_id,
        "versions": {version_id: snapshot.model_dump(mode="json", by_alias=True)},
        "from_catalogue_item": write.from_catalogue_item,
        "from_catalogue_intake": write.from_catalogue_intake,
    }
    return Source.model_validate(payload)


def _build_merged_version_snapshot(existing: Source, write: SourceWriteRequest) -> SourceVersion:
    """Build the version snapshot for a write, inheriting what the body leaves out.

    Each of ``_INHERITED_ON_ABSENCE`` inherits from the ``current`` version (the
    one this write replaces or bumps from) on ABSENCE from the body, not on its
    value: ``views: []``, ``header: null``, ``schema: null``, ``transform: null``,
    ``transport: null`` and ``archive: false`` are how a client clears each one,
    so a PUT that only edits the description must not read as any of them.
    """
    snapshot = write.to_version_snapshot()
    edited = existing.versions[existing.current]
    inherited = {
        field: getattr(edited, field)
        for field in _INHERITED_ON_ABSENCE
        if field not in write.model_fields_set
    }
    return snapshot.model_copy(update=inherited) if inherited else snapshot


def _schema_pin_for_bump(schema: SourceSchema) -> tuple[Any, ...]:
    """Schema fields that change the table shape or retention / engine DDL."""
    return (
        schema.meta_schema,
        schema.meta_schema_version,
        schema.derived_schema,
        schema.derived_schema_version,
        schema.additional_fields,
        schema.ttl_days,
        schema.engine,
    )


def _header_pin_for_bump(header: SourceHeader | None) -> tuple[str | None, str | None]:
    """Common-header type and version. Absent header is a distinct pin from a defaulted one."""
    if header is None:
        return (None, None)
    return (header.type, header.version)


def _transform_pin_for_bump(transform: SourceTransform | None) -> dict[str, Any] | None:
    """The transform fields that change the table, so a deployed edit needs a version."""
    if transform is None:
        return None
    return transform.model_dump(mode="json", exclude=_TRANSFORM_KEYS_WITHOUT_TABLE_EFFECT)


def source_version_bump_required(previous: SourceVersion, updated: SourceVersion) -> bool:
    """True when a deployed source needs a new major version id for this snapshot change.

    Bumps when the composed table would change: schema pins (meta / derived /
    additional), ``ttl_days``, ``engine``, common-header type/version, ``views``,
    or table-affecting ``transform`` fields.

    ``transport``, ``archive``, ``transform.variant``, ``transform.mode``,
    ``transform.detect`` and ``fetcher.routes`` are deliberately absent: they move records around, and a version id exists to
    pin the shape of the table those records land in.
    """
    prev_schema = previous.effective_schema()
    new_schema = updated.effective_schema()
    if _schema_pin_for_bump(prev_schema) != _schema_pin_for_bump(new_schema):
        return True
    if _header_pin_for_bump(previous.header) != _header_pin_for_bump(updated.header):
        return True
    # Any view change bumps: the standard set, a field_map pin, per-view
    # custom_mappings, or the sigma view's taxonomy/category/service.
    prev_views = [v.model_dump(mode="json") for v in previous.views]
    new_views = [v.model_dump(mode="json") for v in updated.views]
    if prev_views != new_views:
        return True
    return _transform_pin_for_bump(previous.transform) != _transform_pin_for_bump(updated.transform)


def table_fingerprint(version: SourceVersion) -> str:
    """Return a hash of what shapes the version's table, the fields a new version is cut for."""
    header = version.header
    pins = {
        "schema": version.effective_schema().model_dump(mode="json", exclude_defaults=True),
        # Never compared with the default, which moves when dfe-schemas releases a header.
        "header": [header.type, header.version] if header else None,
        "views": [view.model_dump(mode="json", exclude_defaults=True) for view in version.views],
        "transform": version.transform.model_dump(
            mode="json", exclude=_TRANSFORM_KEYS_WITHOUT_TABLE_EFFECT, exclude_defaults=True
        )
        if version.transform is not None
        else None,
    }
    return hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()


def draft_build_version_to_invalidate(existing: Source, updated: Source) -> str | None:
    """Return a version id whose persisted source-build should be dropped after an edit.

    Drops builds for draft work: versions that are not the live ``deployed_version``,
    including the pre-deploy case (``deployed_version`` is null). In-place bump-worthy
    schema/mapping changes on such a version invalidate its build. When a new major
    version is appended from the live deployed ``current``, the deployed version's
    build is kept.
    """
    deployed = updated.deployed_version
    current = updated.current

    if existing.current == current:
        if deployed is not None and deployed == current:
            return None
        previous = existing.versions[current]
        new_snap = updated.versions[current]
        if source_version_bump_required(previous, new_snap):
            return current
        return None

    bumped_from = existing.current
    if deployed is not None and deployed == bumped_from:
        return None
    if bumped_from not in updated.versions:
        return None
    previous = existing.versions[bumped_from]
    new_snap = updated.versions[bumped_from]
    if source_version_bump_required(previous, new_snap):
        return bumped_from
    return None


def _reject_origin_or_table_paradigm_change(
    previous: SourceVersion, updated: SourceVersion
) -> None:
    """Refuse an update that swaps intake origin or drops back onto the shared table.

    Origin (receiver vs fetcher) is fixed for the life of a source: the apps and
    routing compiled around it assume one intake. A pinned ``meta_schema`` means
    the source owns its own ClickHouse table. Clearing it would move records onto
    ``main``, which an update is not allowed to do.
    """
    if previous.origin != updated.origin:
        raise ValueError(
            f"Cannot change source origin from {previous.origin!r} to {updated.origin!r}: "
            "a source keeps one origin, receiver, fetcher or external, for its whole life"
        )
    previous_owns_table = bool(previous.effective_schema().meta_schema)
    updated_owns_table = bool(updated.effective_schema().meta_schema)
    if previous_owns_table and not updated_owns_table:
        raise ValueError(
            "Cannot remove the meta schema: once a source owns its own table it "
            "cannot move back to the shared main table"
        )


def apply_source_write_update(existing: Source, write: SourceWriteRequest) -> Source:
    """Persist a write: bump major version only when ``current`` is deployed and pins/mappings change."""
    snapshot = _build_merged_version_snapshot(existing, write)
    current_id = existing.current
    previous = existing.versions[current_id]
    _reject_origin_or_table_paradigm_change(previous, snapshot)

    append_version = (
        existing.deployed_version is not None
        and existing.deployed_version == current_id
        and source_version_bump_required(previous, snapshot)
    )

    merged_versions = dict(existing.versions)
    if append_version:
        new_version_id = next_major_source_version(existing.versions)
        if new_version_id in existing.versions:
            raise ValueError(f"Refusing to overwrite existing version {new_version_id!r}")
        merged_versions[new_version_id] = snapshot
        target_current = new_version_id
    else:
        merged_versions[current_id] = snapshot
        target_current = current_id

    payload: dict[str, Any] = {
        "source": existing.source,
        "resource_type": existing.resource_type,
        "display_name": write.display_name
        if write.display_name is not None
        else existing.display_name,
        "description": write.description if write.description is not None else existing.description,
        "from_catalogue_item": (
            write.from_catalogue_item
            if write.from_catalogue_item is not None
            else existing.from_catalogue_item
        ),
        "from_catalogue_intake": (
            write.from_catalogue_intake
            if write.from_catalogue_intake is not None
            else existing.from_catalogue_intake
        ),
        "state": write.effective_state(existing.state),
        "deployed_version": _derive_deployed_version(
            existing_deployed=existing.deployed_version,
            snapshot=snapshot,
            source_name=existing.source,
            version_id=target_current,
        ),
        "current": target_current,
        "versions": {
            vid: ver.model_dump(mode="json", by_alias=True) for vid, ver in merged_versions.items()
        },
    }
    return Source.model_validate(payload)


# ---------------------------------------------------------------------------
# Source: Top-Level Model
# ---------------------------------------------------------------------------


class Source(BaseModel):
    """The top-level data entity in the DFE platform.

    A Source represents a distinct data stream entering the platform.
    Everything flows from the _source label.

    See docs/data-plane/source.md for the full specification.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    source: str = Field(..., description="The _source label -- immutable identifier")
    resource_type: ResourceType = Field(
        default="custom",
        description="core for engine-owned sources, custom for operator-created ones",
    )
    display_name: str | None = Field(default=None, description="Human-readable display name")
    description: str | None = Field(default=None, description="Source description")
    from_catalogue_item: str | None = Field(
        default=None,
        description="Catalogue entry this source was created from; absent when written by hand",
    )
    from_catalogue_intake: CatalogueIntake | None = Field(
        default=None,
        description=CATALOGUE_INTAKE_DESCRIPTION,
    )
    state: SourceState = Field(
        default="active",
        description="Lifecycle state: active (all on), dormant (schema pre-positioned, "
        "routing/transform off), disabled (all off, table retained)",
    )
    deployed_version: str | None = Field(
        default=None,
        description="Version deployed to ClickHouse / runtime (null until first deploy)",
    )
    current: str = Field(
        default=_DEFAULT_SOURCE_VERSION,
        description="Working version (latest definition)",
    )
    versions: dict[str, SourceVersion] = Field(
        default_factory=dict,
        description="Version id -> configuration snapshot",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy_or_versioned(cls, data: Any) -> Any:
        """Accept legacy flat YAML/API bodies and normalize to the version tree."""
        if not isinstance(data, dict):
            return data

        data = dict(data)
        # Legacy boolean lifecycle: map `enabled` onto the tri-state when the
        # input does not declare `state` (enabled==True -> active, False ->
        # disabled). `state` wins when both are present.
        enabled_raw = data.pop("enabled", None)
        if "state" not in data and enabled_raw is not None:
            data["state"] = "active" if enabled_raw else "disabled"

        if data.get("versions"):
            top_match = data.pop("match", None)
            top_transform = data.pop("transform", None)
            if top_match is not None or top_transform is not None:
                versions = data["versions"]
                for ver in versions.values() if isinstance(versions, dict) else ():
                    if not isinstance(ver, dict):
                        continue
                    if top_match is not None and "match" not in ver:
                        ver["match"] = top_match
                    if top_transform is not None and "transform" not in ver:
                        ver["transform"] = top_transform
            current = data.get("current") or data.get("deployed_version")
            if current and "current" not in data:
                data["current"] = current
            return data

        version_id = _DEFAULT_SOURCE_VERSION
        header_raw = data.pop("header", None)

        version_body: dict[str, Any] = {
            "date_time": data.pop("date_time", None) or date.today().isoformat()
        }
        if header_raw is not None:
            version_body["header"] = header_raw

        if "schema" in data:
            version_body["schema"] = data.pop("schema")
        elif "schema_config" in data:
            version_body["schema"] = data.pop("schema_config")

        for key in _VERSIONED_KEYS:
            if key in ("header", "schema", "schema_config"):
                continue
            if key in data:
                version_body[key] = data.pop(key)

        data.setdefault("current", version_id)
        data["versions"] = {version_id: version_body}
        return data

    @field_validator("source")
    @classmethod
    def _validate_source_name(cls, v: str) -> str:
        """Enforce _source naming rules."""
        return validate_source_name(v)

    @field_validator("resource_type", mode="before")
    @classmethod
    def _coerce_resource_type(cls, value: Any) -> ResourceType:
        if value == "core":
            return "core"
        return "custom"

    @model_validator(mode="after")
    def _validate_versions_and_display_name(self) -> Source:
        """Default display_name and ensure version pointers are valid."""
        if self.display_name is None:
            # The word separator in a source name is the hyphen, so that is what
            # becomes a space when a display name is derived rather than given.
            self.display_name = self.source.replace("-", " ").title()

        if not self.versions:
            raise ValueError("versions must contain at least one version entry")

        if self.current not in self.versions:
            raise ValueError(f"current version '{self.current}' is not defined in versions")
        if self.deployed_version is not None and self.deployed_version not in self.versions:
            raise ValueError(
                f"deployed_version '{self.deployed_version}' is not defined in versions"
            )
        self._validate_origin_declared()
        return self

    def _validate_origin_declared(self) -> None:
        # An operator's source must say how its data arrives. Only a core source may omit both: it fronts the catch-all landing table, which takes what the receiver could not place, so a match rule would shadow every rule after it.
        if self.resource_type == "core":
            return
        for version_id, version in self.versions.items():
            if version.origin is None:
                raise ValueError(f"version '{version_id}': {_ONE_ORIGIN}: set exactly one")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def enabled(self) -> bool:
        """Compat accessor over the tri-state: enabled == (state == active).

        Serialized on API responses so boolean consumers keep working.
        """
        return self.state == "active"

    def runtime_version_id(self) -> str:
        """Version used for runtime accessors when ``deployed_version`` is unset."""
        return self.deployed_version or self.current

    def version(self, version_id: str | None = None) -> SourceVersion:
        """Return a specific version snapshot (defaults to deployed, else current)."""
        vid = version_id or self.runtime_version_id()
        try:
            return self.versions[vid]
        except KeyError as e:
            raise ValueError(f"Source version '{vid}' is not defined") from e

    def live_versions(self) -> tuple[SourceVersion, SourceVersion]:
        """Return the version as deployed and as edited since, which can be the same one."""
        return self.version(), self.version(self.current)

    @property
    def header(self) -> SourceHeader:
        """Deployed version header (legacy accessor, defaults the profile when unauthored)."""
        return self.version().effective_header()

    @property
    def schema_config(self) -> SourceSchema:
        """Deployed version schema config (legacy accessor, empty default when unauthored)."""
        return self.version().effective_schema()

    @property
    def views(self) -> list[SourceView]:
        """Deployed version naming-standard views (legacy accessor)."""
        return self.version().views

    def view_for(self, standard: str, *, default_standard: str = "") -> SourceView | None:
        """Deployed version's view entry for *standard*, or None when not declared."""
        return self.version().view_for(standard, default_standard=default_standard)

    @property
    def fetcher(self) -> SourceFetcher | None:
        """Deployed version fetcher config (legacy accessor)."""
        return self.version().fetcher

    def fetcher_orgs(self) -> set[str]:
        """Return each version's fetcher org. A fetcher naming none is an empty name."""
        fetchers = [version.fetcher for version in self.versions.values()]
        return {fetcher.org or "" for fetcher in fetchers if fetcher is not None}

    @property
    def external(self) -> SourceExternal | None:
        """Deployed version's external origin, where the customer's pipeline writes the landing topic."""
        return self.version().external

    def external_orgs(self) -> set[str]:
        """Return each org an external pipeline of any version names.

        One that lists tenant ids and no org names an empty org, which no caller holds.
        """
        pipelines = [self.external_pipeline(version_id) for version_id in self.versions]
        return {
            pipeline.org or ""
            for pipeline in pipelines
            if pipeline is not None and (pipeline.org or pipeline.allowed_org_ids)
        }

    def external_pipeline(self, version_id: str | None = None) -> ExternalPipeline | None:
        """The customer's pipeline on *version_id*, as origin or transform, or None without one."""
        version = self.version(version_id)
        if version.external is not None:
            return version.external
        transform = version.transform
        return transform if transform is not None and transform.is_external else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def match(self) -> SourceMatch | None:
        """Receiver match rule on the deployed version (serialized for API compat)."""
        return self.version().match

    @computed_field  # type: ignore[prop-decorator]
    @property
    def when(self) -> str | None:
        """The CEL Fast condition on the deployed version, in place of a match."""
        return self.version().when

    @property
    def aliases(self) -> dict[str, list[str]]:
        """The deployed version's aliases, per compatibility profile."""
        return self.version().aliases

    @property
    def compat_profiles(self) -> list[CompatBinding] | None:
        """The compatibility profiles the deployed version binds, None for the deployment's."""
        return self.version().compat_profiles

    @computed_field  # type: ignore[prop-decorator]
    @property
    def transform(self) -> SourceTransform | None:
        """Transform config on the deployed version (serialized for API compat)."""
        return self.version().transform

    @computed_field  # type: ignore[prop-decorator]
    @property
    def origin(self) -> SourceOrigin | None:
        """How the deployed version's data enters: a receiver match, a fetcher, the customer's pipeline, or nothing."""
        return self.version().origin

    @computed_field  # type: ignore[prop-decorator]
    @property
    def transport(self) -> SourceTransport | None:
        """Declared transport on the deployed version (None = the deployment default)."""
        return self.version().transport

    @computed_field  # type: ignore[prop-decorator]
    @property
    def archive(self) -> bool:
        """Whether the deployed version keeps the raw record."""
        return self.version().archive

    def landing_label(self) -> str:
        """The ``_source`` label this source's records carry when they land."""
        fetcher = self.fetcher
        if fetcher is None:
            return self.source
        return fetcher.landing_label(self.source)

    @property
    def table_topic_type(self) -> FetcherTopic:
        """Where the working ``current`` version's records land: own table or main.

        A pinned ``meta_schema`` on ``current`` means that version has its own
        ClickHouse table. Without one, it shares the platform landing table
        (``main``) -- even when a still-deployed older version pinned a schema.
        """
        return "own" if self.version(self.current).effective_schema().meta_schema else "main"

    # -----------------------------------------------------------------
    # Derived properties
    # -----------------------------------------------------------------

    @property
    def topic_land(self) -> str:
        """Kafka topic this source's records arrive on, before any transform.

        Derived from the landing LABEL, not the source name: a fetcher pushing to
        the main topic arrives on the platform's landing topic rather than one of
        its own name, exactly as it lands in the shared table. Whether that topic
        is this source's to manage is ``owns_landing_topic``.
        """
        return landing_topic(self.landing_label())

    @property
    def owns_landing_topic(self) -> bool:
        """Whether this source's landing topic is its own to create and delete."""
        return self.landing_label() == self.source

    @property
    def topic_load(self) -> str | None:
        """Kafka topic for transformed data (only if transform exists)."""
        return transformed_topic(self.source) if self.transform else None

    @property
    def table_name(self) -> str:
        """ClickHouse table name (same as _source label)."""
        return self.source

    def to_yaml_dict(self) -> dict[str, Any]:
        """Serialize to a dict suitable for YAML output.

        Top-level identity and routing. Versioned config under ``versions``.
        """
        data: dict[str, Any] = {
            "source": self.source,
            "display_name": self.display_name,
            "state": self.state,
            "current": self.current,
            "versions": {vid: ver.to_yaml_dict() for vid, ver in sorted(self.versions.items())},
        }
        # Written only when set, so an operator's stored source keeps the shape it had before core sources existed.
        if self.resource_type == "core":
            data["resource_type"] = self.resource_type
        if self.deployed_version is not None:
            data["deployed_version"] = self.deployed_version
        if self.description is not None:
            data["description"] = self.description
        if self.from_catalogue_item is not None:
            data["from_catalogue_item"] = self.from_catalogue_item
        if self.from_catalogue_intake is not None:
            data["from_catalogue_intake"] = self.from_catalogue_intake
        return data


# --- Version GET response (API) ---


class SourceVersionGetResponse(BaseModel):
    """Source payload for a single requested version (mirrors ``MetaSchemaGetResponse``)."""

    model_config = ConfigDict(populate_by_name=True)

    source: str = Field(..., description="Source name (_source label)")
    resource_type: ResourceType = Field(
        default="custom",
        description="core for engine-owned sources, custom for operator-created ones",
    )
    display_name: str | None = Field(default=None, description="Human-readable display name")
    description: str | None = Field(default=None, description="Source description")
    state: SourceState = Field(default="active", description="Lifecycle state")
    enabled: bool = Field(default=True, description="Compat accessor (state == active)")
    current: str = Field(..., description="Working version id")
    deployed_version: str | None = Field(
        default=None,
        description="Version deployed to ClickHouse / runtime (null until first deploy)",
    )
    selected: str = Field(..., description="Version id requested in the URL path")
    versions: list[str] = Field(..., description="All version ids defined on this source")
    previous_deployed_versions: list[str] = Field(
        default_factory=list,
        description=(
            "Version ids with a successful deploy in source-deploys history, "
            "excluding the live deployed_version"
        ),
    )
    current_table_topic_type: FetcherTopic = Field(
        description=(
            "Where the working ``current`` version lands: ``own`` when that version "
            "pins a meta schema, ``main`` when it does not (even if a deployed older "
            "version still has its own table)"
        ),
    )
    version: SourceVersion = Field(
        ..., description="Immutable configuration snapshot for ``selected``"
    )


# --- List / summary response models (API) ---


class SourceSummaryObject(BaseModel):
    """Summary row for paginated source list (mirrors ``SchemaSummaryObject``)."""

    name: str = Field(description="Source name (_source label)")
    resource_type: ResourceType = Field(
        default="custom",
        description="core for engine-owned sources, custom for operator-created ones",
    )
    display_name: str | None = Field(default=None, description="Human-readable display name")
    description: str | None = Field(default=None, description="Source description")
    state: SourceState = Field(default="active", description="Lifecycle state")
    enabled: bool = Field(default=True, description="Compat accessor (state == active)")
    current: str = Field(description="Working version id")
    deployed_version: str | None = Field(
        default=None,
        description="Version deployed to ClickHouse / runtime (null until first deploy)",
    )
    versions: list[str] = Field(description="All defined version ids")
    updated_at: str = Field(default="", description="Last updated timestamp (ISO 8601)")
    header_type: str | None = Field(
        default=None,
        description="Common header profile type (deployed version)",
    )
    has_transform: bool = Field(
        default=False, description="Whether a transform stage is configured"
    )
    has_fetcher: bool = Field(default=False, description="Whether a fetcher is configured")
    origin: SourceOrigin | None = Field(
        default=None,
        description="How data enters: a receiver match, a fetcher, the customer's own pipeline (external), or null when nothing selects it",
    )
    current_table_topic_type: FetcherTopic = Field(
        description=(
            "Where the working ``current`` version lands: ``own`` when that version "
            "pins a meta schema, ``main`` when it does not (even if a deployed older "
            "version still has its own table)"
        ),
    )
    views: list[str] = Field(
        default_factory=list,
        description="Naming-standard views on the deployed version (standard names)",
    )


PathTree[SourceSummaryObject].model_rebuild()
SourceSummaryTree = PathTree[SourceSummaryObject]
"""Source list tree grouped by path segments derived from the source name."""


class SourceSummaryPage(Page[SourceSummaryObject]):
    """A page of source summaries, with the folder tree over every match in ``objects``."""

    objects: SourceSummaryTree

    @classmethod
    def from_summaries(
        cls, summaries: list[SourceSummaryObject], query: ListQuery, bound: dict[str, Any]
    ) -> SourceSummaryPage:
        """Page ``summaries`` and tree all of them."""
        page = paginate(summaries, query, bound=bound)
        return cls(
            **dict(page), objects=SourceSummaryTree.from_paths(summaries, path=lambda obj: obj.name)
        )
