"""Tests for field map resolver -- two-tier merge logic."""

import pytest

from dfe_engine.fieldmap.models import FieldMap
from dfe_engine.fieldmap.registry import FieldMapError, FieldMapRegistry
from dfe_engine.fieldmap.resolver import (
    resolve_field_map,
    resolve_registry_mappings,
)

# ---------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------


def _make_map(
    standard: str = "sigma",
    source: str | None = None,
    mappings: dict[str, str] | None = None,
) -> FieldMap:
    return FieldMap(standard=standard, source=source, mappings=mappings or {})


# ---------------------------------------------------------------
# resolve_field_map
# ---------------------------------------------------------------


class TestResolveFieldMap:
    def test_both_none_returns_empty(self):
        assert resolve_field_map(None, None) == {}

    def test_default_only(self):
        default = _make_map(mappings={"User": "user_name", "Image": "process_name"})
        result = resolve_field_map(default_map=default)
        assert result == {"User": "user_name", "Image": "process_name"}

    def test_source_only(self):
        source = _make_map(
            source="windows-audit",
            mappings={"User": "account_name"},
        )
        result = resolve_field_map(source_map=source)
        assert result == {"User": "account_name"}

    def test_source_overrides_default(self):
        default = _make_map(mappings={"User": "user_name", "Image": "process_name"})
        source = _make_map(
            source="windows-audit",
            mappings={"User": "account_name"},
        )
        result = resolve_field_map(default, source)
        assert result["User"] == "account_name"
        assert result["Image"] == "process_name"

    def test_default_entries_preserved(self):
        default = _make_map(mappings={"A": "a", "B": "b", "C": "c"})
        source = _make_map(source="src", mappings={"B": "b_override"})
        result = resolve_field_map(default, source)
        assert result == {"A": "a", "B": "b_override", "C": "c"}

    def test_disjoint_maps_merge(self):
        default = _make_map(mappings={"A": "a", "B": "b"})
        source = _make_map(source="src", mappings={"C": "c", "D": "d"})
        result = resolve_field_map(default, source)
        assert result == {"A": "a", "B": "b", "C": "c", "D": "d"}

    def test_empty_source_returns_default(self):
        default = _make_map(mappings={"User": "user_name"})
        source = _make_map(source="src", mappings={})
        result = resolve_field_map(default, source)
        assert result == {"User": "user_name"}

    def test_empty_default_returns_source(self):
        default = _make_map(mappings={})
        source = _make_map(source="src", mappings={"User": "account_name"})
        result = resolve_field_map(default, source)
        assert result == {"User": "account_name"}

    def test_both_empty_returns_empty(self):
        default = _make_map(mappings={})
        source = _make_map(source="src", mappings={})
        result = resolve_field_map(default, source)
        assert result == {}


# ---------------------------------------------------------------
# resolve_registry_mappings (incl. the SourceView field_map pin)
# ---------------------------------------------------------------


@pytest.fixture
def fm_registry(tmp_path):
    reg = FieldMapRegistry(
        field_maps_directory=tmp_path / "field-maps",
        writable=True,
        refresh_interval=0,
        shipped_directory=tmp_path / "no-shipped-maps",
    )
    yield reg
    reg.close()


class TestResolveRegistryMappings:
    def _seed(self, fm_registry):
        fm_registry.save_map(FieldMap(standard="sigma", mappings={"A": "default_a", "B": "b"}))
        fm_registry.save_map(
            FieldMap(standard="sigma", source="windows-audit", mappings={"A": "convention_a"})
        )
        fm_registry.save_map(
            FieldMap(standard="sigma", source="corp-pin", mappings={"A": "pinned_a"})
        )

    def test_source_name_convention(self, fm_registry):
        self._seed(fm_registry)
        result = resolve_registry_mappings(fm_registry, "sigma", "windows-audit")
        assert result == {"A": "convention_a", "B": "b"}

    def test_field_map_pin_bare_name(self, fm_registry):
        """A field_map pin REPLACES the source-name convention layer."""
        self._seed(fm_registry)
        result = resolve_registry_mappings(
            fm_registry, "sigma", "windows-audit", field_map="corp-pin"
        )
        assert result == {"A": "pinned_a", "B": "b"}

    def test_field_map_pin_standard_slash_name(self, fm_registry):
        self._seed(fm_registry)
        result = resolve_registry_mappings(
            fm_registry, "sigma", "windows-audit", field_map="sigma/corp-pin"
        )
        assert result == {"A": "pinned_a", "B": "b"}

    def test_field_map_standard_mismatch_raises(self, fm_registry):
        self._seed(fm_registry)
        with pytest.raises(FieldMapError, match="ecs"):
            resolve_registry_mappings(
                fm_registry, "sigma", "windows-audit", field_map="ecs/corp-pin"
            )

    def test_missing_pinned_map_leaves_default_only(self, fm_registry):
        self._seed(fm_registry)
        result = resolve_registry_mappings(
            fm_registry, "sigma", "windows-audit", field_map="no_such_map"
        )
        assert result == {"A": "default_a", "B": "b"}

    def test_no_maps_returns_empty(self, fm_registry):
        assert resolve_registry_mappings(fm_registry, "sigma", "windows-audit") == {}

    def test_default_only(self, fm_registry):
        fm_registry.save_map(FieldMap(standard="sigma", mappings={"EventID": "event_id"}))
        assert resolve_registry_mappings(fm_registry, "sigma", "windows-audit") == {
            "EventID": "event_id"
        }

    def test_source_map_only(self, fm_registry):
        fm_registry.save_map(
            FieldMap(standard="ecs", source="syslog", mappings={"source.ip": "src_ip"})
        )
        assert resolve_registry_mappings(fm_registry, "ecs", "syslog") == {"source.ip": "src_ip"}

    def test_no_source_name_reads_the_default_alone(self, fm_registry):
        self._seed(fm_registry)
        assert resolve_registry_mappings(fm_registry, "sigma", None) == {
            "A": "default_a",
            "B": "b",
        }

    @pytest.mark.parametrize("field_map", [None, "_default", "sigma/_default"])
    def test_the_shipped_default_can_be_left_out(self, tmp_path, field_map):
        shipped = tmp_path / "shipped" / "sigma"
        shipped.mkdir(parents=True)
        (shipped / "_default.yaml").write_text(
            "standard: sigma\nmappings:\n  A: shipped_a\n", encoding="utf-8"
        )
        reg = FieldMapRegistry(
            tmp_path / "operator",
            writable=True,
            refresh_interval=0,
            shipped_directory=tmp_path / "shipped",
        )

        def left() -> dict:
            return resolve_registry_mappings(
                reg, "sigma", "windows-audit", field_map=field_map, shipped=False
            )

        try:
            assert left() == {}
            reg.save_map(FieldMap(standard="sigma", mappings={"A": "operators_a"}))
            assert left() == {"A": "operators_a"}
        finally:
            reg.close()


def test_a_delete_during_a_resolve_does_not_bring_in_the_shipped_map(tmp_path):
    class _DeletedOnceRead(FieldMapRegistry):
        def operator_document(self, standard, source=None):
            found = super().operator_document(standard, source)
            if found is not None and source is None:
                self.delete_map(standard)
            return found

    shipped = tmp_path / "shipped" / "sigma"
    shipped.mkdir(parents=True)
    (shipped / "_default.yaml").write_text(
        "standard: sigma\nmappings:\n  A: shipped_a\n", encoding="utf-8"
    )
    reg = _DeletedOnceRead(
        tmp_path / "operator",
        writable=True,
        refresh_interval=0,
        shipped_directory=tmp_path / "shipped",
    )
    reg.save_map(FieldMap(standard="sigma", mappings={"A": "operators_a"}))

    try:
        result = resolve_registry_mappings(reg, "sigma", "windows-audit", shipped=False)
    finally:
        reg.close()

    assert result == {"A": "operators_a"}
