"""Tests for FieldMap Pydantic model."""

import pytest
from pydantic import ValidationError

from dfe_engine.fieldmap.models import FieldMap, Renames, Values
from dfe_engine.source.models import LogSource

# ---------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------


def _make_field_map(
    standard: str = "sigma",
    source: str | None = None,
    mappings: dict[str, str] | None = None,
    **kwargs,
) -> FieldMap:
    """Create a minimal FieldMap for testing."""
    return FieldMap(
        standard=standard,
        source=source,
        mappings=mappings or {},
        **kwargs,
    )


# ---------------------------------------------------------------
# Basic Creation
# ---------------------------------------------------------------


class TestFieldMapBasic:
    def test_minimal_creation(self):
        fm = _make_field_map()
        assert fm.standard == "sigma"
        assert fm.source is None
        assert fm.mappings == {}
        assert fm.version is None
        assert fm.description is None
        assert fm.inherits is None

    def test_full_creation(self):
        fm = _make_field_map(
            standard="ecs",
            source="windows-audit",
            mappings={"source.ip": "source_ip"},
            version="8.11",
            description="ECS for windows",
            inherits="_default",
        )
        assert fm.standard == "ecs"
        assert fm.source == "windows-audit"
        assert fm.mappings == {"source.ip": "source_ip"}
        assert fm.version == "8.11"
        assert fm.description == "ECS for windows"
        assert fm.inherits == "_default"

    def test_to_yaml_dict_excludes_none(self):
        fm = _make_field_map(mappings={"User": "user_name"})
        data = fm.to_yaml_dict()
        assert "version" not in data
        assert "description" not in data
        assert "inherits" not in data
        assert "source" not in data
        assert data["standard"] == "sigma"
        assert data["mappings"] == {"User": "user_name"}

    def test_to_yaml_dict_excludes_empty_mappings(self):
        fm = _make_field_map()
        data = fm.to_yaml_dict()
        assert "mappings" not in data

    def test_to_yaml_dict_round_trip(self):
        fm = _make_field_map(
            standard="ecs",
            source="windows-audit",
            mappings={"source.ip": "source_ip", "user.name": "user_name"},
            version="8.11",
        )
        data = fm.to_yaml_dict()
        restored = FieldMap.model_validate(data)
        assert restored.standard == fm.standard
        assert restored.source == fm.source
        assert restored.mappings == fm.mappings
        assert restored.version == fm.version

    def test_from_dict(self):
        data = {
            "standard": "cim",
            "source": "linux-syslog",
            "mappings": {"src_ip": "source_ip"},
        }
        fm = FieldMap.model_validate(data)
        assert fm.standard == "cim"
        assert fm.source == "linux-syslog"


# ---------------------------------------------------------------
# Validation
# ---------------------------------------------------------------


class TestFieldMapValidation:
    def test_standard_forced_lowercase(self):
        fm = _make_field_map(standard="SIGMA")
        assert fm.standard == "sigma"

    def test_source_forced_lowercase(self):
        fm = _make_field_map(source="Windows-Audit")
        assert fm.source == "windows-audit"

    def test_invalid_standard_raises(self):
        with pytest.raises(ValueError, match="must match"):
            _make_field_map(standard="123bad")

    def test_invalid_standard_special_chars(self):
        with pytest.raises(ValueError, match="must match"):
            _make_field_map(standard="sigma-ecs")

    def test_invalid_source_raises(self):
        """``source`` holds a _source label, so it answers to the source-name rule."""
        with pytest.raises(ValueError, match="DNS-1123 label"):
            _make_field_map(source="123bad")

    def test_invalid_source_special_chars(self):
        with pytest.raises(ValueError, match="DNS-1123 label"):
            _make_field_map(source="windows.audit")

    def test_source_underscore_refused_like_a_source_name(self):
        """The two ends cannot drift: an underscore is refused in both places."""
        with pytest.raises(ValueError, match="use '-' instead of '_'"):
            _make_field_map(source="windows_audit")

    def test_only_a_default_map_renames_rules(self):
        steps = {"windows": [{"fields": {"Image": "exe"}}]}
        assert FieldMap(standard="ecs", sigma=steps).is_default
        with pytest.raises(ValidationError, match="only a standard's default map"):
            FieldMap(standard="ecs", source="audit", sigma=steps)

    def test_standard_required(self):
        with pytest.raises(Exception):
            FieldMap(mappings={"a": "b"})  # ty: ignore[missing-argument]  # the missing field is the point of the test


# ---------------------------------------------------------------
# Properties
# ---------------------------------------------------------------


class TestFieldMapProperties:
    def test_is_default_true(self):
        fm = _make_field_map()
        assert fm.is_default is True

    def test_is_default_false(self):
        fm = _make_field_map(source="windows-audit")
        assert fm.is_default is False


def test_a_sigma_step_and_its_product_are_read_in_lower_case():
    steps = [
        {"category": "Network_Connection", "values": {"Initiated": {"true": "egress"}}},
        {"service": "AuditD", "fields": {"a0": "x"}},
    ]
    found = FieldMap.model_validate({"standard": "ours", "sigma": {"Windows": steps}}).sigma

    [values, renames] = found["windows"]
    assert isinstance(values, Values)
    assert isinstance(renames, Renames)
    assert (values.category, renames.service) == ("network_connection", "auditd")


def test_a_sigma_product_named_twice_in_different_case_is_refused():
    steps = [{"fields": {"a0": "x"}}]

    with pytest.raises(ValidationError, match="'windows' is named twice"):
        FieldMap.model_validate({"standard": "ours", "sigma": {"windows": steps, "Windows": []}})


def test_the_log_source_schema_says_what_the_model_checks():
    schema = LogSource.model_json_schema()

    assert [each["required"] for each in schema["anyOf"]] == [["category"], ["service"]]
    assert schema["properties"]["where"]["items"]["propertyNames"]["pattern"] == r"\S"
