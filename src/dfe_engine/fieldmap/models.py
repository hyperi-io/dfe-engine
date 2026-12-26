"""Field map model -- Pydantic model for standard-to-DFE field mappings.

A FieldMap defines where each field of a naming standard (Sigma, ECS, CIM, or one
an operator adds) is read from on a DFE table: a column, a path inside ``_json``,
or both.

Usage:
    from dfe_engine.fieldmap.models import FieldMap

    fm = FieldMap.model_validate(yaml_data)
    fm_dict = fm.to_yaml_dict()
"""

from typing import Any

from pydantic import BaseModel, Field, field_validator

from dfe_engine.source.models import STANDARD_NAME_PATTERN, FieldTarget, validate_source_name

DEFAULT_MAP_NAME = "_default"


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
