"""Field map model -- Pydantic model for standard-to-DFE field mappings.

A FieldMap defines where each field of a naming standard (Sigma, ECS, CIM, or one
an operator adds) is read from on a DFE table: a column, a path inside ``_json``,
or both.

Usage:
    from dfe_engine.fieldmap.models import FieldMap

    fm = FieldMap.model_validate(yaml_data)
    fm_dict = fm.to_yaml_dict()
"""

from collections.abc import Mapping
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from dfe_engine.source.models import (
    STANDARD_NAME_PATTERN,
    FieldTarget,
    LogSource,
    validate_source_name,
)

DEFAULT_MAP_NAME = "_default"


type _Name = Annotated[str, Field(min_length=1, pattern=r"\S")]


class _Scoped(BaseModel):
    """A step for the rules of one log source, matched whatever its case."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    category: str | None = Field(default=None, description="Only rules of this Sigma category")
    service: str | None = Field(default=None, description="Only rules of this Sigma service")

    @field_validator("category", "service")
    @classmethod
    def _lower(cls, v: str | None) -> str | None:
        return None if v is None else v.lower()


class Renames(_Scoped):
    """Sigma field names and the standard's, for the rules of one log source.

    A field with several names is tested under each of them. Whole names are renamed
    before the starts of names.
    """

    fields: Mapping[_Name, _Name | Annotated[tuple[_Name, ...], Field(min_length=1)]] = Field(
        default_factory=dict, description="Sigma field -> the standard's field, or several"
    )
    prefixes: Mapping[_Name, str] = Field(
        default_factory=dict, description="Start of a field's name -> what replaces it"
    )

    @model_validator(mode="after")
    def _renames_something(self) -> Self:
        if not self.fields and not self.prefixes:
            raise ValueError("a step needs fields or prefixes")
        return self


class Values(_Scoped):
    r"""Where the standard's events hold other values than a Sigma rule writes.

    A rule is rejected when it tests a field of ``values`` for a value not listed, or a
    field of ``refused`` for a value holding one of its texts. Both ignore case, and
    apply before any field is renamed. A backslash refused for ``User`` splits a
    ``DOMAIN\name`` value where the standard has an ``AccountDomain``.
    """

    values: Mapping[_Name, Annotated[Mapping[_Name, _Name], Field(min_length=1)]] = Field(
        default_factory=dict,
        description="Sigma field -> the value a rule writes -> the events' value",
    )
    refused: Mapping[_Name, Annotated[tuple[str, ...], Field(min_length=1)]] = Field(
        default_factory=dict,
        description="Sigma field -> texts its values never hold. An empty text is every value",
    )

    @model_validator(mode="after")
    def _says_something(self) -> Self:
        if not self.values and not self.refused:
            raise ValueError("a step needs values or refused")
        return self


class LogSources(BaseModel):
    """Which of a source's events each Sigma log source means, in the standard's names."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    log_sources: tuple[LogSource, ...] = Field(..., min_length=1)


class FieldMap(BaseModel):
    """A mapping from a detection/analytics standard's fields to DFE columns.

    Two-tier resolution: a default map applies to all sources for a
    standard, and source-specific maps override individual entries.

    Attributes:
        standard: Standard identifier (e.g. "sigma", "ecs", "cim").
        source: Source name this map applies to, or None for default map.
        version: Standard version (e.g. "8.11" for ECS). Informational.
        description: Human-readable description.
        inherits: Reference to base map (e.g. "_default"). Declarative
            -- the resolver does not auto-fetch, caller is responsible.
        mappings: Dict of standard_field -> column name, or a FieldTarget.
        sigma: How a Sigma rule's fields are renamed to this standard's, and which events
            each log source means, by the rule's product. Only the default map of a
            standard is read for it.
    """

    standard: str = Field(..., description="Standard identifier (sigma, ecs, cim, ...)")
    source: str | None = Field(
        default=None,
        description="Source name, or None for the default map",
    )
    version: str | None = Field(
        default=None,
        description="Standard version (e.g. '8.11' for ECS)",
    )
    description: str | None = Field(default=None, description="Human description")
    inherits: str | None = Field(
        default=None,
        description="Reference to base map (declarative)",
    )
    mappings: dict[str, str | FieldTarget] = Field(
        default_factory=dict,
        description="standard_field -> column name, or {column, json_path, type}",
    )
    sigma: dict[str, list[str | Renames | Values | LogSources]] = Field(
        default_factory=dict,
        description=(
            "Sigma product ('*' for the rest) -> the steps that rename a rule's fields to this "
            "standard's, each a mapping an installed pySigma package holds or the renames, the "
            "values its events hold and the events each of its log sources means"
        ),
    )

    @field_validator("standard")
    @classmethod
    def _validate_standard(cls, v: str) -> str:
        v = v.lower()
        if not STANDARD_NAME_PATTERN.match(v):
            raise ValueError(f"Standard '{v}' must match [a-z][a-z0-9_]*")
        return v

    @field_validator("source")
    @classmethod
    def _validate_source(cls, v: str | None) -> str | None:
        """Hold ``source`` to the one source-name rule, not a second copy of it."""
        if v is None:
            return None
        return validate_source_name(v.lower())

    @field_validator("sigma")
    @classmethod
    def _lower_products(cls, v: dict[str, list[Any]]) -> dict[str, list[Any]]:
        lowered: dict[str, list[Any]] = {}
        for product, steps in v.items():
            if product.lower() in lowered:
                raise ValueError(f"product '{product.lower()}' is named twice, in different case")
            lowered[product.lower()] = steps
        return lowered

    @model_validator(mode="after")
    def _only_a_default_renames_rules(self) -> Self:
        if self.sigma and self.source is not None:
            raise ValueError("only a standard's default map takes sigma")
        return self

    @property
    def is_default(self) -> bool:
        """Whether this is the default map for its standard."""
        return self.source is None

    def to_yaml_dict(self) -> dict[str, Any]:
        """Serialize to a dict suitable for YAML output.

        Excludes None values for clean output.
        """
        data = self.model_dump(mode="json", exclude_none=True)
        for key in list(data.keys()):
            if isinstance(data[key], (dict, list)) and not data[key]:
                del data[key]
        return data
