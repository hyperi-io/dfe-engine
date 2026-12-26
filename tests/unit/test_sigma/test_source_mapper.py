"""Tests for SigmaSourceMapper -- Source-based Sigma field mapping."""

from collections.abc import Collection

import pytest

from dfe_engine.fieldmap.models import FieldMap
from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.ingest.models import IngestRules
from dfe_engine.source.models import Source, SourceView
from dfe_engine.source.registry import SourceNotFoundError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_source(
    name: str = "windows-audit",
    *,
    sigma: SourceView | None = None,
    enabled: bool = True,
    engine: str = "MergeTree",
) -> Source:
    """Create a minimal Source for testing."""
    data: dict = {
        "source": name,
        "enabled": enabled,
        "match": {"field": "tags.collector.type", "value": name},
        "schema": {
            "engine": engine,
        },
    }
    if sigma is not None:
        data["views"] = [sigma.model_dump(mode="json")]
    return Source.model_validate(data)


def _make_sigma(
    taxonomy: str | None = "windows",
    mappings: dict[str, str] | None = None,
) -> SourceView:
    """Create a sigma SourceView entry."""
    return SourceView(
        standard="sigma",
        taxonomy=taxonomy,
        custom_mappings=mappings or {},
    )


class FakeSourceRegistry:
    """Minimal mock of SourceRegistry for unit tests."""

    def __init__(self, sources: list[Source] | None = None) -> None:
        self._sources = {s.source: s for s in (sources or [])}

    def get_source(self, source_name: str) -> Source:
        if source_name not in self._sources:
            raise SourceNotFoundError(f"Source '{source_name}' not found")
        return self._sources[source_name]

    def get_all_sources(
        self, enabled_only: bool = False, *, states: Collection[str] | None = None
    ) -> list[Source]:
        sources = list(self._sources.values())
        if states is not None:
            return [s for s in sources if s.state in states]
        if enabled_only:
            sources = [s for s in sources if s.enabled]
        return sources

    def ingest_rules(self) -> IngestRules:
        return IngestRules()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def windows_sigma():
    return _make_sigma(
        taxonomy="windows",
        mappings={
            "EventID": "event_id",
            "CommandLine": "command_line",
            "Image": "process_name",
            "ParentImage": "parent_process_name",
        },
    )


@pytest.fixture
def linux_sigma():
    return _make_sigma(
        taxonomy="linux",
        mappings={
            "exe": "process_name",
            "cmdline": "command_line",
        },
    )


@pytest.fixture
def empty_sigma():
    return _make_sigma(taxonomy=None, mappings={})


@pytest.fixture
def source_registry(windows_sigma, linux_sigma, empty_sigma):
    sources = [
        _make_source("windows-audit", sigma=windows_sigma),
        _make_source("linux-syslog", sigma=linux_sigma),
        _make_source("network-flow", sigma=empty_sigma),
        _make_source("raw-passthrough"),  # no sigma at all
        _make_source("disabled-source", sigma=windows_sigma, enabled=False),
    ]
    return FakeSourceRegistry(sources)


@pytest.fixture
def mapper(source_registry):
    from dfe_engine.sigma.source_mapper import SigmaSourceMapper

    return SigmaSourceMapper(
        source_registry,
    )


# ---------------------------------------------------------------------------
# Tests: get_source
# ---------------------------------------------------------------------------


class TestGetSource:
    def test_get_existing_source(self, mapper):
        source = mapper.get_source("windows-audit")
        assert source.source == "windows-audit"

    def test_get_missing_source_raises(self, mapper):
        with pytest.raises(SourceNotFoundError):
            mapper.get_source("nonexistent")


# ---------------------------------------------------------------------------
# Tests: get_field_mappings
# ---------------------------------------------------------------------------


class TestGetFieldMappings:
    def test_returns_sigma_mappings(self, mapper):
        mappings = mapper.get_field_mappings("windows-audit")
        assert mappings == {
            "EventID": "event_id",
            "CommandLine": "command_line",
            "Image": "process_name",
            "ParentImage": "parent_process_name",
        }

    def test_returns_empty_for_no_sigma_config(self, mapper):
        mappings = mapper.get_field_mappings("raw-passthrough")
        assert mappings == {}

    def test_returns_empty_for_empty_mappings(self, mapper):
        mappings = mapper.get_field_mappings("network-flow")
        assert mappings == {}

    def test_returns_linux_mappings(self, mapper):
        mappings = mapper.get_field_mappings("linux-syslog")
        assert mappings == {
            "exe": "process_name",
            "cmdline": "command_line",
        }

    def test_missing_source_raises(self, mapper):
        with pytest.raises(SourceNotFoundError):
            mapper.get_field_mappings("nonexistent")


# ---------------------------------------------------------------------------
# Tests: get_sources_for_logsource
# ---------------------------------------------------------------------------


class TestGetSourcesForLogsource:
    def test_match_by_product_windows(self, mapper):
        matches = mapper.get_sources_for_logsource(product="windows")
        names = [s.source for s in matches]
        assert "windows-audit" in names
        assert "linux-syslog" not in names

    def test_match_by_product_linux(self, mapper):
        matches = mapper.get_sources_for_logsource(product="linux")
        names = [s.source for s in matches]
        assert "linux-syslog" in names
        assert "windows-audit" not in names

    def test_case_insensitive_product(self, mapper):
        matches = mapper.get_sources_for_logsource(product="Windows")
        names = [s.source for s in matches]
        assert "windows-audit" in names

    def test_no_match_returns_empty(self, mapper):
        matches = mapper.get_sources_for_logsource(product="macos")
        assert matches == []

    def test_no_product_returns_empty(self, mapper):
        matches = mapper.get_sources_for_logsource()
        assert matches == []

    def test_disabled_sources_excluded(self, mapper):
        """get_sources_for_logsource only queries enabled sources."""
        matches = mapper.get_sources_for_logsource(product="windows")
        names = [s.source for s in matches]
        # disabled-source has windows taxonomy but is disabled
        assert "disabled-source" not in names

    def test_service_narrowing_excludes_wrong_source(self):
        # Two same-product sources - a sysmon-service rule must bind ONLY
        # the sysmon source, not the audit source that declares a different service.
        audit = _make_source(
            "windows-audit",
            sigma=SourceView(standard="sigma", taxonomy="windows", service="audit"),
        )
        sysmon = _make_source(
            "windows-sysmon",
            sigma=SourceView(standard="sigma", taxonomy="windows", service="sysmon"),
        )
        bare = _make_source("windows-any", sigma=SourceView(standard="sigma", taxonomy="windows"))
        from dfe_engine.sigma.source_mapper import SigmaSourceMapper

        m = SigmaSourceMapper(
            FakeSourceRegistry([audit, sysmon, bare]),
        )

        names = {s.source for s in m.get_sources_for_logsource(product="windows", service="sysmon")}
        assert "windows-sysmon" in names
        assert "windows-audit" not in names  # wrong service, excluded
        assert "windows-any" in names  # no declared service -> matches any


# ---------------------------------------------------------------------------
# Tests: FieldMapRegistry integration
# ---------------------------------------------------------------------------


@pytest.fixture
def field_maps_dir(tmp_path):
    d = tmp_path / "field-maps"
    d.mkdir()
    return d


@pytest.fixture
def fm_registry(field_maps_dir):
    reg = FieldMapRegistry(
        field_maps_directory=field_maps_dir,
        writable=True,
        refresh_interval=0,
        shipped_directory=field_maps_dir.parent / "no-shipped-maps",
    )
    yield reg
    reg.close()


@pytest.fixture
def mapper_with_registry(source_registry, fm_registry):
    from dfe_engine.sigma.source_mapper import SigmaSourceMapper

    return SigmaSourceMapper(source_registry, field_map_registry=fm_registry)


class TestFieldMapRegistryIntegration:
    def test_inline_mappings_win_over_registry(self, mapper_with_registry, fm_registry):
        """LANDMINE 5 guard: inline custom_mappings WIN per-key over the registry (locked)."""
        fm_registry.save_map(
            FieldMap(
                standard="sigma",
                mappings={"EventID": "registry_event_id", "RegistryOnly": "registry_col"},
            )
        )
        mappings = mapper_with_registry.get_field_mappings("windows-audit")
        # The source's inline custom_mappings override the registry per-key...
        assert mappings["EventID"] == "event_id"
        # ...while registry-only keys survive in the merge.
        assert mappings["RegistryOnly"] == "registry_col"

    def test_inline_only_when_no_registry_maps(self, mapper_with_registry):
        """When the registry has no sigma maps, the inline custom_mappings stand alone."""
        mappings = mapper_with_registry.get_field_mappings("windows-audit")
        assert mappings["EventID"] == "event_id"

    def test_source_specific_override_from_registry(self, mapper_with_registry, fm_registry):
        """Source-specific registry map overrides default registry map.

        Uses keys the source's inline custom_mappings do NOT declare, so the
        two-tier registry resolution is what decides them.
        """
        fm_registry.save_map(
            FieldMap(
                standard="sigma",
                mappings={"User": "default_user", "Extra": "extra_col"},
            )
        )
        fm_registry.save_map(
            FieldMap(
                standard="sigma",
                source="windows-audit",
                mappings={"User": "win_user"},
            )
        )
        mappings = mapper_with_registry.get_field_mappings("windows-audit")
        assert mappings["User"] == "win_user"
        assert mappings["Extra"] == "extra_col"

    def test_field_map_pin_honoured(self, fm_registry):
        """A sigma view's field_map pins the registry override layer end-to-end."""
        from dfe_engine.sigma.source_mapper import SigmaSourceMapper

        fm_registry.save_map(
            FieldMap(standard="sigma", mappings={"User": "default_user", "EventID": "event_id"})
        )
        # The source-name convention map: bypassed when the view pins another.
        fm_registry.save_map(
            FieldMap(standard="sigma", source="windows-audit", mappings={"User": "convention_user"})
        )
        fm_registry.save_map(
            FieldMap(standard="sigma", source="corp-pin", mappings={"User": "pinned_user"})
        )
        source = _make_source(
            "windows-audit",
            sigma=SourceView(
                standard="sigma",
                taxonomy="windows",
                field_map="corp-pin",
                custom_mappings={"EventID": "inline_event_id"},
            ),
        )
        m = SigmaSourceMapper(
            FakeSourceRegistry([source]),
            field_map_registry=fm_registry,
        )

        mappings = m.get_field_mappings("windows-audit")
        assert mappings["User"] == "pinned_user"  # pin, not the convention map
        assert mappings["EventID"] == "inline_event_id"  # inline still wins per-key

    def test_field_map_pin_standard_slash_form(self, fm_registry):
        """The 'standard/name' pin form resolves. A mismatched standard raises."""
        from dfe_engine.fieldmap.registry import FieldMapError
        from dfe_engine.sigma.source_mapper import SigmaSourceMapper

        fm_registry.save_map(
            FieldMap(standard="sigma", source="corp-pin", mappings={"User": "pinned_user"})
        )
        good = _make_source(
            "windows-audit",
            sigma=SourceView(standard="sigma", taxonomy="windows", field_map="sigma/corp-pin"),
        )
        bad = _make_source(
            "linux-syslog",
            sigma=SourceView(standard="sigma", taxonomy="linux", field_map="ecs/corp-pin"),
        )
        m = SigmaSourceMapper(
            FakeSourceRegistry([good, bad]),
            field_map_registry=fm_registry,
        )

        assert m.get_field_mappings("windows-audit")["User"] == "pinned_user"
        with pytest.raises(FieldMapError, match="ecs"):
            m.get_field_mappings("linux-syslog")

    def test_no_registry_behaves_like_legacy(self, mapper):
        """Without field_map_registry, mapper behaves identically to legacy."""
        mappings = mapper.get_field_mappings("windows-audit")
        assert mappings == {
            "EventID": "event_id",
            "CommandLine": "command_line",
            "Image": "process_name",
            "ParentImage": "parent_process_name",
        }


@pytest.mark.parametrize(("default", "matched"), [("sigma", ["winlog"]), ("ecs", [])])
def test_a_view_naming_no_standard_is_a_sigma_view_when_sigma_is_the_default(default, matched):
    source = Source.model_validate(
        {
            "source": "winlog",
            "match": {"field": "tags.collector.type", "value": "winlog"},
            "views": [{"taxonomy": "windows"}],
        }
    )
    from dfe_engine.sigma.source_mapper import SigmaSourceMapper

    mapper = SigmaSourceMapper(FakeSourceRegistry([source]), default_standard=default)

    found = mapper.get_sources_for_logsource(product="windows")

    assert [s.source for s in found] == matched


def test_a_source_that_lands_in_the_shared_table_has_no_fields_for_a_rule(fm_registry):
    source = Source.model_validate(
        {
            "source": "cloud-feed",
            "fetcher": {"source_type": "aws", "topic": "main", "config": {}},
            "views": [{"standard": "sigma", "taxonomy": "aws"}],
        }
    )
    from dfe_engine.sigma.source_mapper import SigmaSourceMapper

    mapper = SigmaSourceMapper(
        FakeSourceRegistry([source]), fm_registry, "ecs", column_types=lambda _: {"_json": "JSON"}
    )

    with pytest.raises(ValueError, match="shared main table"):
        mapper.get_rule_fields("cloud-feed")
