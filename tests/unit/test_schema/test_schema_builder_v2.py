"""Tests for SchemaBuilderV2 (schema_builder_v2.py)."""

import pytest

from dfe_engine.fieldmap.models import FieldMap
from dfe_engine.fieldmap.registry import FieldMapRegistry
from dfe_engine.schema.applier import read_table
from dfe_engine.schema.schema_builder_v2 import (
    SchemaBuildError,
    SchemaBuilderV2,
    SchemaBuildResult,
    source_column_types,
)
from dfe_engine.settings import DFESettings, SchemasSettings
from dfe_engine.source.models import Source, inherited_header_version
from dfe_engine.source.type_registry import TypeRegistry
from dfe_engine.yaml_utils import yaml_dump


@pytest.fixture
def registry() -> TypeRegistry:
    return TypeRegistry.default()


@pytest.fixture
def builder(registry: TypeRegistry) -> SchemaBuilderV2:
    return SchemaBuilderV2(registry=registry)


@pytest.fixture
def schemas_dir(tmp_path):
    """Create a temp schemas directory with meta_schema + derived."""
    # meta_schema
    yaml_dump(
        {
            "columns": [
                {"name": "user_name", "type": "string", "use_case": "dimension"},
                {"name": "message", "type": "text", "use_case": "word_search"},
                {"name": "event_id", "type": "integer"},
            ]
        },
        tmp_path / "meta.yaml",
    )

    # derived_schema: selects message out of the three, and re-indexes it
    yaml_dump(
        {
            "base": "meta",
            "current": "1.0.0",
            "versions": {
                "1.0.0": {
                    "date": "2026-09-21",
                    "summary": "message only",
                    "select": [{"name": "message", "index": "substring_search"}],
                }
            },
        },
        tmp_path / "derived.yaml",
    )

    # additional_fields
    yaml_dump(
        {
            "columns": [
                {
                    "name": "severity",
                    "type": "string",
                    "attribute": ["lowcardinality"],
                    "use_case": "dimension",
                },
            ]
        },
        tmp_path / "additional.yaml",
    )

    # Every column the view tests map to, so a precedence assertion is not
    # answered by the missing-column filter instead.
    view_columns = [
        "user_name",
        "event_id",
        "source_ip",
        "x",
        "custom_user",
        "default_user",
        "convention_user",
        "pinned_user",
        "inline_user",
        "pinned_event_id",
        "cs_event_id",
    ]
    yaml_dump(
        {"columns": [{"name": name, "type": "string"} for name in view_columns]},
        tmp_path / "view_meta.yaml",
    )

    return tmp_path


def _make_source(
    schemas_dir=None,
    *,
    meta_schema=None,
    derived_schema=None,
    additional_fields=None,
    header_type="timeseries",
    ttl_days=90,
    engine="",  # empty = inherit the builder's default_engine (default MergeTree)
    views=None,
) -> Source:
    """Helper to create a Source with schema config."""
    schema_config = {}
    if meta_schema:
        schema_config["meta_schema"] = str(meta_schema)
    if derived_schema:
        schema_config["derived_schema"] = str(derived_schema)
    if additional_fields:
        schema_config["additional_fields"] = str(additional_fields)
    schema_config["ttl_days"] = ttl_days
    schema_config["engine"] = engine

    data = {
        "source": "test-source",
        "match": {"field": "tags.collector.type", "value": "test-source"},
        "schema": schema_config,
    }
    # header_type None authors no header at all, the shape #400 is about.
    if header_type is not None:
        data["header"] = {"type": header_type, "version": "1.0.0"}
    if views:
        data["views"] = views

    return Source.model_validate(data)


# -- Build -----------------------------------------------------------


class TestBuild:
    def test_basic_build_with_meta_schema(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="meta.yaml")
        result = builder.build(source)

        assert isinstance(result, SchemaBuildResult)
        assert result.source_name == "test-source"
        assert result.validation_errors == []

        # Profile columns + source columns
        names = [c.name for c in result.columns]
        assert "_timestamp_load" in names  # from timeseries profile
        assert "_timestamp" in names
        assert "user_name" in names  # from meta_schema
        assert "message" in names

        # DDL generated
        assert "CREATE TABLE IF NOT EXISTS" in result.create_table_ddl
        assert "test-source" in result.create_table_ddl

    def test_build_meta_schema_registry_path_without_suffix(self, registry, tmp_path):
        meta_dir = tmp_path / "meta" / "aws"
        meta_dir.mkdir(parents=True)
        yaml_dump(
            {
                "current": "1.0.0",
                "versions": {
                    "1.0.0": {
                        "columns": [{"name": "event_name", "type": "string"}],
                    }
                },
            },
            meta_dir / "cloudtrail.yaml",
        )
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=tmp_path)
        source = _make_source(
            meta_schema="meta/aws/cloudtrail",
            header_type="minimal",
        )
        result = builder.build(source)
        assert "event_name" in [c.name for c in result.columns]

    def test_build_meta_schema_when_unsuffixed_path_is_a_directory(self, registry, tmp_path):
        dest_dir = tmp_path / "meta" / "test" / "test"
        dest_dir.mkdir(parents=True)
        yaml_dump(
            {
                "current": "1.0.0",
                "versions": {
                    "1.0.0": {
                        "columns": [{"name": "tags_marker", "type": "string"}],
                    }
                },
            },
            tmp_path / "meta" / "test" / "test.yaml",
        )
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=tmp_path)
        source = _make_source(
            meta_schema="meta/test/test",
            header_type="minimal",
            ttl_days=0,
        )
        result = builder.build(source)
        assert "tags_marker" in [c.name for c in result.columns]

    def test_build_with_derived_and_additional(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(
            meta_schema="meta.yaml",
            derived_schema="derived.yaml",
            additional_fields="additional.yaml",
        )
        result = builder.build(source)

        names = [c.name for c in result.columns]

        # The derived schema selects message and drops the rest of the base.
        assert "message" in names
        assert "user_name" not in names
        assert "event_id" not in names

        # It re-indexes what it selected, and nothing else about the column moves.
        msg_col = next(c for c in result.columns if c.name == "message")
        assert msg_col.use_case == "substring_search"
        assert msg_col.type == "text"

        # additional_fields still appends -- that layer is unchanged
        assert "severity" in names

        assert "ngrams(3)" in result.create_table_ddl

    def test_build_with_derived_keeps_a_column_promoted_after_the_selection(
        self, registry, schemas_dir
    ):
        yaml_dump(
            {
                "columns": [
                    {"name": "message", "type": "text"},
                    {"name": "user_name", "type": "string"},
                    {
                        "name": "probe_value",
                        "type": "string",
                        "expr": "@source: probe.value",
                        "_field_type": "promoted",
                    },
                ]
            },
            schemas_dir / "promoted_meta.yaml",
        )
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="promoted_meta.yaml", derived_schema="derived.yaml")

        result = builder.build(source)

        names = [c.name for c in result.columns]
        assert "probe_value" in names
        assert "probe_value" in read_table(result.create_table_ddl).columns
        assert "user_name" not in names

    def test_build_minimal_profile(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="meta.yaml", header_type="minimal")
        result = builder.build(source)

        names = [c.name for c in result.columns]
        assert "_timestamp_load" in names
        assert "_uuid" in names
        assert "_raw" not in names  # minimal has no _raw

    def test_build_passthrough_profile(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="meta.yaml", header_type="passthrough")
        result = builder.build(source)

        names = [c.name for c in result.columns]
        assert "_json" in names
        assert "_timestamp" not in names  # passthrough has no _timestamp

    def test_build_no_meta_schema(self, registry):
        """Source with no meta_schema -> only profile columns."""
        builder = SchemaBuilderV2(registry=registry)
        source = _make_source()
        result = builder.build(source)

        names = [c.name for c in result.columns]
        # Only timeseries profile columns
        assert "_timestamp_load" in names
        assert "_org_id" in names
        assert "user_name" not in names

    def test_build_without_header_uses_the_default_profile(self, registry, schemas_dir):
        """Omitted header takes timeseries. It must not resolve to ``.yaml``."""
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = Source.model_validate(
            {
                "source": "test-source",
                "match": {"field": "tags.collector.type", "value": "test-source"},
                "schema": {"meta_schema": "meta.yaml", "ttl_days": 0, "engine": ""},
            }
        )
        result = builder.build(source)
        names = [c.name for c in result.columns]
        assert "user_name" in names
        assert "_timestamp_load" in names

    @pytest.mark.parametrize(
        "header_type", ["", "   ", "common-header", "common-header/", ".yml", ".yaml"]
    )
    def test_build_with_blank_header_type_does_not_look_for_dot_yaml(
        self, registry, schemas_dir, header_type
    ):
        """A source added with no profile name must not load common-header/.yaml."""
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="meta.yaml", header_type=header_type, ttl_days=0)
        result = builder.build(source)
        names = [c.name for c in result.columns]
        assert "user_name" in names
        assert "_timestamp_load" not in names

    def test_build_engine_config(self, registry, schemas_dir):
        # A per-source engine pin selects any permitted MergeTree-family VARIANT
        # (not just plain MergeTree). Replicated is NOT declared here: dfe-schemas
        # adds it at DDL time, the one form every DFE table takes.
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(
            meta_schema="meta.yaml",
            engine="ReplacingMergeTree",
        )
        result = builder.build(source)
        assert "ENGINE = ReplicatedReplacingMergeTree\n" in result.create_table_ddl

    def test_build_engine_parameterised(self, registry, schemas_dir):
        # A parameterised variant keeps its params (no double-parens, no dropped arg).
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(
            meta_schema="meta.yaml",
            engine="ReplacingMergeTree(_timestamp_load)",
        )
        result = builder.build(source)
        assert "ENGINE = ReplicatedReplacingMergeTree(_timestamp_load)" in result.create_table_ddl

    def test_build_engine_deployment_default(self, registry, schemas_dir):
        # An empty source engine inherits the deployment default_engine.
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            default_engine="AggregatingMergeTree",
        )
        source = _make_source(meta_schema="meta.yaml")  # engine left empty
        result = builder.build(source)
        assert "ENGINE = ReplicatedAggregatingMergeTree\n" in result.create_table_ddl

    def test_build_ttl_config(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="meta.yaml", ttl_days=365)
        result = builder.build(source)
        assert "INTERVAL 365 DAY" in result.create_table_ddl

    def test_build_ttl_deployment_default(self, registry, schemas_dir):
        # A source that sets no ttl_days inherits the deployment default.
        builder = SchemaBuilderV2(
            registry=registry, schemas_base_dir=schemas_dir, default_ttl_days=90
        )
        source = _make_source(meta_schema="meta.yaml", ttl_days=None)
        result = builder.build(source)
        assert "INTERVAL 90 DAY" in result.create_table_ddl

    def test_build_ttl_source_wins_over_deployment_default(self, registry, schemas_dir):
        builder = SchemaBuilderV2(
            registry=registry, schemas_base_dir=schemas_dir, default_ttl_days=90
        )
        source = _make_source(meta_schema="meta.yaml", ttl_days=365)
        result = builder.build(source)
        assert "INTERVAL 365 DAY" in result.create_table_ddl
        assert "INTERVAL 90 DAY" not in result.create_table_ddl

    def test_build_ttl_source_zero_overrides_the_default_with_no_ttl(self, registry, schemas_dir):
        builder = SchemaBuilderV2(
            registry=registry, schemas_base_dir=schemas_dir, default_ttl_days=90
        )
        source = _make_source(meta_schema="meta.yaml", ttl_days=0)
        result = builder.build(source)
        assert "TTL" not in result.create_table_ddl
        cfg = builder.build_ddl_config_for_version(source, source.runtime_version_id())
        assert cfg.ttl_days == 0

    def test_build_ttl_default_zero_emits_no_ttl(self, registry, schemas_dir):
        builder = SchemaBuilderV2(
            registry=registry, schemas_base_dir=schemas_dir, default_ttl_days=0
        )
        source = _make_source(meta_schema="meta.yaml", ttl_days=None)
        result = builder.build(source)
        assert "TTL" not in result.create_table_ddl

    def test_build_profile_metadata_in_comment(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="meta.yaml")
        result = builder.build(source)
        assert "@profile: timeseries" in result.create_table_ddl
        assert "@profile_version: 1.0.0" in result.create_table_ddl


# -- Sources that author no header -----------------------------------


class TestUnauthoredHeader:
    """An absent header means the default profile everywhere, not a profile in one
    half and none in the other."""

    def test_a_source_with_no_header_gets_the_columns_its_ddl_config_declares(
        self, registry, schemas_dir
    ):
        builder = SchemaBuilderV2(
            registry=registry, schemas_base_dir=schemas_dir, default_ttl_days=90
        )
        source = _make_source(meta_schema="meta.yaml", header_type=None, ttl_days=None)

        cfg = builder.build_ddl_config_for_version(source, source.runtime_version_id())
        result = builder.build(source)
        names = [c.name for c in result.columns]

        assert cfg.profile_name == "timeseries"
        assert cfg.profile_version == inherited_header_version()
        # The retention the config declares rides a column the table now carries.
        assert cfg.ttl_columns == ["_timestamp_load"]
        assert "_timestamp_load" in names
        assert "_org_id" in names
        assert "user_name" in names
        assert "INTERVAL 90 DAY" in result.create_table_ddl

    def test_an_unauthored_header_inherits_the_builder_default(self, registry, schemas_dir):
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            default_header_type="minimal",
            default_header_version="1.0.0",
        )
        source = _make_source(meta_schema="meta.yaml", header_type=None, ttl_days=0)

        cfg = builder.build_ddl_config_for_version(source, source.runtime_version_id())

        assert cfg.profile_name == "minimal"
        assert cfg.profile_version == "1.0.0"

    def test_an_authored_header_ignores_the_builder_default(self, registry, schemas_dir):
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            default_header_type="minimal",
            default_header_version="1.0.1",
        )
        source = _make_source(meta_schema="meta.yaml", header_type="timeseries", ttl_days=0)

        cfg = builder.build_ddl_config_for_version(source, source.runtime_version_id())

        assert cfg.profile_name == "timeseries"
        assert cfg.profile_version == "1.0.0"

    def test_a_source_with_no_header_renders_as_one_that_writes_the_default(
        self, registry, schemas_dir
    ):
        builder = SchemaBuilderV2(
            registry=registry, schemas_base_dir=schemas_dir, default_ttl_days=90
        )
        unauthored = builder.build(
            _make_source(meta_schema="meta.yaml", header_type=None, ttl_days=None)
        )
        explicit = builder.build(
            _make_source(meta_schema="meta.yaml", header_type="timeseries", ttl_days=None)
        )

        assert [c.name for c in unauthored.columns] == [c.name for c in explicit.columns]
        for clause in (
            "PARTITION BY toYYYYMMDD(_timestamp_load)",
            "ORDER BY (`_timestamp_load`, `_timestamp`, `_org_id`)",
            "@profile: timeseries",
        ):
            assert clause in unauthored.create_table_ddl
            assert clause in explicit.create_table_ddl


# -- Sigma View ------------------------------------------------------


class TestSigmaView:
    def test_sigma_view_from_inline_custom_mappings(self, registry, schemas_dir):
        """A sigma view with inline custom_mappings renders without any registry."""
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(
            meta_schema="meta.yaml",
            views=[
                {
                    "standard": "sigma",
                    "custom_mappings": {"User": "user_name", "EventID": "event_id"},
                }
            ],
        )
        result = builder.build(source)

        assert "sigma" in result.view_ddls
        assert "test-source_sigma" in result.view_ddls["sigma"]
        assert "`user_name` AS `User`" in result.view_ddls["sigma"]
        assert "`event_id` AS `EventID`" in result.view_ddls["sigma"]

    def test_no_views_config(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="meta.yaml")
        result = builder.build(source)
        assert result.view_ddls == {}


# -- Validation ------------------------------------------------------


class TestValidation:
    def test_validation_errors_reported(self, registry, tmp_path):
        """Invalid use_case -> validation error in result."""
        yaml_dump(
            {
                "columns": [
                    {"name": "x", "type": "integer", "use_case": "word_search"},
                ]
            },
            tmp_path / "bad_meta.yaml",
        )
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=tmp_path)
        source = _make_source(meta_schema="bad_meta.yaml")
        result = builder.build(source)
        assert len(result.validation_errors) > 0


# -- Error Handling --------------------------------------------------


class TestErrors:
    def test_invalid_profile(self, registry):
        builder = SchemaBuilderV2(registry=registry)
        data = {
            "source": "bad-source",
            "match": {"field": "tags.collector.type", "value": "bad-source"},
            "header": {"type": "nonexistent_profile"},
            "schema": {},
        }
        source = Source.model_validate(data)
        with pytest.raises(SchemaBuildError, match="profile"):
            builder.build(source)

    def test_missing_meta_schema_file(self, registry, tmp_path):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=tmp_path)
        source = _make_source(meta_schema="missing.yaml")
        with pytest.raises(SchemaBuildError, match="meta_schema"):
            builder.build(source)


# -- View DDL Integration (FieldMapRegistry) ------------------------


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


class TestViewDDLIntegration:
    def test_no_views_without_registry_or_inline(self, registry, schemas_dir):
        """Without a registry, a view with no inline mappings produces no DDL."""
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(
            meta_schema="meta.yaml",
            views=[{"standard": "sigma"}],
        )
        result = builder.build(source)
        assert result.view_ddls == {}

    def test_no_views_without_declared_views(self, registry, schemas_dir, fm_registry):
        """With registry but no views on source, no view DDLs."""
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(meta_schema="meta.yaml")
        result = builder.build(source)
        assert result.view_ddls == {}

    def test_generates_views_for_declared_standards(self, registry, schemas_dir, fm_registry):
        """LANDMINE 6 guard: each declared standard renders."""
        fm_registry.save_map(
            FieldMap(
                standard="sigma",
                mappings={"EventID": "event_id", "User": "user_name"},
            )
        )
        fm_registry.save_map(
            FieldMap(
                standard="ecs",
                mappings={"source.ip": "source_ip"},
            )
        )
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="view_meta.yaml",
            views=[{"standard": "sigma"}, {"standard": "ecs"}],
        )
        result = builder.build(source)

        assert "sigma" in result.view_ddls
        assert "ecs" in result.view_ddls
        assert "test-source_sigma" in result.view_ddls["sigma"]
        assert "test-source_ecs" in result.view_ddls["ecs"]
        assert "`user_name` AS `User`" in result.view_ddls["sigma"]

    def test_skips_standard_with_no_maps(self, registry, schemas_dir, fm_registry):
        """If a declared standard has no maps, it's excluded from view_ddls."""
        fm_registry.save_map(FieldMap(standard="sigma", mappings={"X": "x"}))
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="view_meta.yaml",
            views=[{"standard": "sigma"}, {"standard": "ecs"}],
        )
        result = builder.build(source)

        assert "sigma" in result.view_ddls
        assert "ecs" not in result.view_ddls

    def test_inline_custom_mappings_merge_with_registry(self, registry, schemas_dir, fm_registry):
        """LANDMINE 5 guard: inline custom_mappings merge onto the registry base."""
        fm_registry.save_map(FieldMap(standard="sigma", mappings={"EventID": "event_id"}))
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="meta.yaml",
            views=[{"standard": "sigma", "custom_mappings": {"User": "user_name"}}],
        )
        result = builder.build(source)

        # ONE merged sigma view carries both the registry and inline mappings.
        assert "`user_name` AS `User`" in result.view_ddls["sigma"]
        assert "`event_id` AS `EventID`" in result.view_ddls["sigma"]

    def test_inline_custom_mappings_win_over_registry(self, registry, schemas_dir, fm_registry):
        """LANDMINE 5 guard: inline WINS per-key over the registry map (locked)."""
        fm_registry.save_map(
            FieldMap(standard="sigma", mappings={"User": "user_name", "EventID": "event_id"})
        )
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="view_meta.yaml",
            views=[{"standard": "sigma", "custom_mappings": {"User": "custom_user"}}],
        )
        result = builder.build(source)

        assert "`custom_user` AS `User`" in result.view_ddls["sigma"]
        assert "`user_name` AS `User`" not in result.view_ddls["sigma"]
        assert "`event_id` AS `EventID`" in result.view_ddls["sigma"]

    def test_field_map_pin_honoured(self, registry, schemas_dir, fm_registry):
        """A view's field_map pins the override layer to a NON-source-name map."""
        fm_registry.save_map(
            FieldMap(standard="sigma", mappings={"User": "default_user", "EventID": "event_id"})
        )
        # The source-name convention map: bypassed when the view pins another.
        fm_registry.save_map(
            FieldMap(standard="sigma", source="test-source", mappings={"User": "convention_user"})
        )
        fm_registry.save_map(
            FieldMap(standard="sigma", source="corp-pin", mappings={"User": "pinned_user"})
        )
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="view_meta.yaml",
            views=[{"standard": "sigma", "field_map": "corp-pin"}],
        )
        result = builder.build(source)

        assert "`pinned_user` AS `User`" in result.view_ddls["sigma"]
        assert "convention_user" not in result.view_ddls["sigma"]
        # The _default layer still forms the base under a pin.
        assert "`event_id` AS `EventID`" in result.view_ddls["sigma"]

    def test_field_map_pin_standard_slash_form(self, registry, schemas_dir, fm_registry):
        """The 'standard/name' pin form resolves the same map as the bare name."""
        fm_registry.save_map(
            FieldMap(standard="sigma", source="corp-pin", mappings={"User": "pinned_user"})
        )
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="view_meta.yaml",
            views=[{"standard": "sigma", "field_map": "sigma/corp-pin"}],
        )
        result = builder.build(source)
        assert "`pinned_user` AS `User`" in result.view_ddls["sigma"]

    def test_field_map_pin_standard_mismatch_raises(self, registry, schemas_dir, fm_registry):
        """A pin declaring a DIFFERENT standard than its view is a build error the API answers 400."""
        from dfe_engine.fieldmap.registry import FieldMapError

        fm_registry.save_map(FieldMap(standard="sigma", mappings={"User": "default_user"}))
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="view_meta.yaml",
            views=[{"standard": "sigma", "field_map": "ecs/corp-pin"}],
        )
        with pytest.raises(SchemaBuildError, match="pins standard 'ecs'") as raised:
            builder.build(source)
        assert isinstance(raised.value.__cause__, FieldMapError)

    def test_inline_wins_over_field_map_pin(self, registry, schemas_dir, fm_registry):
        """Inline custom_mappings still WIN per-key on top of a pinned map."""
        fm_registry.save_map(
            FieldMap(
                standard="sigma",
                source="corp-pin",
                mappings={"User": "pinned_user", "EventID": "pinned_event_id"},
            )
        )
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="view_meta.yaml",
            views=[
                {
                    "standard": "sigma",
                    "field_map": "corp-pin",
                    "custom_mappings": {"User": "inline_user"},
                }
            ],
        )
        result = builder.build(source)

        assert "`inline_user` AS `User`" in result.view_ddls["sigma"]
        assert "`pinned_user` AS `User`" not in result.view_ddls["sigma"]
        assert "`pinned_event_id` AS `EventID`" in result.view_ddls["sigma"]

    def test_source_specific_overrides_in_views(self, registry, schemas_dir, fm_registry):
        """Source-specific field map overrides default in view DDL."""
        fm_registry.save_map(
            FieldMap(
                standard="sigma",
                mappings={"EventID": "event_id", "User": "user_name"},
            )
        )
        fm_registry.save_map(
            FieldMap(
                standard="sigma",
                source="test-source",
                mappings={"EventID": "cs_event_id"},
            )
        )
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(
            meta_schema="view_meta.yaml",
            views=[{"standard": "sigma"}],
        )
        result = builder.build(source)

        assert "`cs_event_id` AS `EventID`" in result.view_ddls["sigma"]
        assert "`user_name` AS `User`" in result.view_ddls["sigma"]

    def test_registry_mapping_to_a_missing_column_is_dropped(
        self, registry, schemas_dir, fm_registry
    ):
        """A default map names more columns than the table holds: only the held ones render."""
        fm_registry.save_map(
            FieldMap(
                standard="sigma",
                mappings={"User": "user_name", "Image": "process_executable"},
            )
        )
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(meta_schema="meta.yaml", views=[{"standard": "sigma"}])
        ddl = builder.build(source).view_ddls["sigma"]

        assert "`user_name` AS `User`" in ddl
        assert "process_executable" not in ddl
        assert "`Image`" not in ddl

    def test_view_with_no_usable_mapping_is_not_rendered(self, registry, schemas_dir, fm_registry):
        """No mapped column on the table: no view, rather than one ClickHouse refuses."""
        fm_registry.save_map(FieldMap(standard="sigma", mappings={"Image": "process_executable"}))
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(meta_schema="meta.yaml", views=[{"standard": "sigma"}])

        assert builder.build(source).view_ddls == {}

    def test_inline_mapping_to_a_missing_column_is_dropped(self, registry, schemas_dir):
        """An operator's inline mapping is held to the table too, with no registry at all."""
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(
            meta_schema="meta.yaml",
            views=[
                {
                    "standard": "cim",
                    "custom_mappings": {"user": "user_name", "dest": "destination_domain"},
                }
            ],
        )
        ddl = builder.build(source).view_ddls["cim"]

        assert "`user_name` AS `user`" in ddl
        assert "destination_domain" not in ddl

    def test_inline_only_missing_columns_renders_no_view(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(
            meta_schema="meta.yaml",
            views=[{"standard": "ecs", "custom_mappings": {"host.name": "host_name"}}],
        )

        assert builder.build(source).view_ddls == {}

    def test_header_columns_are_mappable(self, registry, schemas_dir, fm_registry):
        """The profile's columns are on the table too, so a map onto them renders."""
        fm_registry.save_map(
            FieldMap(standard="ecs", mappings={"@timestamp": "_timestamp", "x.y": "nope"})
        )
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=fm_registry,
        )
        source = _make_source(meta_schema="meta.yaml", views=[{"standard": "ecs"}])
        ddl = builder.build(source).view_ddls["ecs"]

        assert "`_timestamp` AS `@timestamp`" in ddl
        assert "nope" not in ddl


class TestDefaultStandard:
    """A view that names no standard is built through the deployment's setting."""

    @pytest.fixture
    def two_standards(self, fm_registry):
        fm_registry.save_map(FieldMap(standard="ecs", mappings={"user.name": "user_name"}))
        fm_registry.save_map(FieldMap(standard="acme", mappings={"who": "user_name"}))
        return fm_registry

    @pytest.mark.parametrize(
        ("setting", "alias"), [("ecs", "user.name"), ("acme", "who")], ids=["ecs", "swapped"]
    )
    def test_the_setting_alone_moves_the_view(
        self, registry, schemas_dir, two_standards, setting, alias
    ):
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=two_standards,
            default_standard=setting,
        )
        source = _make_source(meta_schema="view_meta.yaml", views=[{}])

        views = builder.build(source).view_ddls

        assert list(views) == [setting]
        assert f"`user_name` AS `{alias}`" in views[setting]
        assert f"`test-source_{setting}`" in views[setting]

    def test_the_builder_takes_the_setting_from_the_deployment(self):
        from dfe_engine.schema.schema_builder_v2 import inherited_builder_kwargs
        from dfe_engine.settings import DFESettings, FieldMapSettings

        settings = DFESettings(env="dev", fieldmap=FieldMapSettings(default_standard="acme"))

        assert inherited_builder_kwargs(settings)["default_standard"] == "acme"
        assert FieldMapSettings().default_standard == "ecs"

    def test_two_views_resolving_to_one_standard_are_refused(
        self, registry, schemas_dir, two_standards
    ):
        builder = SchemaBuilderV2(
            registry=registry,
            schemas_base_dir=schemas_dir,
            field_map_registry=two_standards,
            default_standard="ecs",
        )
        source = _make_source(meta_schema="view_meta.yaml", views=[{}, {"standard": "ecs"}])

        with pytest.raises(SchemaBuildError, match="two views"):
            builder.build(source)


class TestLoadColumnsForSourceVersion:
    def test_loads_schema_from_requested_version_snapshot(self, registry, schemas_dir):
        yaml_dump(
            {
                "current": "1.0.0",
                "versions": {
                    "1.0.0": {
                        "columns": [
                            {"name": "user_name", "type": "string", "use_case": "dimension"},
                        ]
                    }
                },
            },
            schemas_dir / "meta_v1.yaml",
        )
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = Source.model_validate(
            {
                "source": "versioned-src",
                "match": {"field": "tags.collector.type", "value": "versioned-src"},
                "deployed_version": "1.0.0",
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date_time": "2026-01-01",
                        "header": {"type": "minimal", "version": "1.0.0"},
                        "schema": {
                            "meta_schema": "meta_v1.yaml",
                            "meta_schema_version": "1.0.0",
                        },
                    },
                    "2.0.0": {
                        "date_time": "2026-02-01",
                        "header": {"type": "minimal", "version": "1.0.0"},
                        "schema": {"additional_fields": "additional.yaml"},
                    },
                },
            }
        )
        v1_names = {
            c.name for c in builder.load_columns_for_source_version(source, source_version="1.0.0")
        }
        v2_names = {
            c.name for c in builder.load_columns_for_source_version(source, source_version="2.0.0")
        }
        assert "user_name" in v1_names
        assert "severity" in v2_names
        assert "user_name" not in v2_names

    def test_unknown_version_raises(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = _make_source(meta_schema="meta.yaml")
        with pytest.raises(SchemaBuildError, match=r"Source version '9\.9\.9'"):
            builder.load_columns_for_source_version(source, source_version="9.9.9")

    def test_build_for_source_version_uses_snapshot(self, registry, schemas_dir):
        builder = SchemaBuilderV2(registry=registry, schemas_base_dir=schemas_dir)
        source = Source.model_validate(
            {
                "source": "versioned-src",
                "match": {"field": "tags.collector.type", "value": "versioned-src"},
                "deployed_version": "1.0.0",
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date_time": "2026-01-01",
                        "header": {"type": "minimal", "version": "1.0.0"},
                        "schema": {"meta_schema": "meta.yaml"},
                    },
                    "2.0.0": {
                        "date_time": "2026-02-01",
                        "header": {"type": "minimal", "version": "1.0.0"},
                        "schema": {"additional_fields": "additional.yaml"},
                    },
                },
            }
        )
        r1 = builder.build_for_source_version(source, source_version="1.0.0")
        r2 = builder.build_for_source_version(source, source_version="2.0.0")
        assert "user_name" in [c.name for c in r1.columns]
        assert "severity" in [c.name for c in r2.columns]
        assert r1.create_table_ddl
        assert r2.create_table_ddl


def test_source_column_types_names_each_columns_clickhouse_type(schemas_dir):
    """A rule compiler reads an IPv6 column by its type, since as text it shows ``::ffff:``."""
    yaml_dump(
        {"columns": [{"name": "src_ip", "type": "ip"}, {"name": "event_id", "type": "integer"}]},
        schemas_dir / "typed.yaml",
    )
    settings = DFESettings(env="dev", schemas=SchemasSettings(schemas_dir=str(schemas_dir)))

    types = source_column_types(_make_source(meta_schema="typed.yaml"), settings=settings)

    assert types["src_ip"] == "Nullable(IPv6)"
    assert types["event_id"] == "Nullable(Int64)"
    assert {"_timestamp_load", "_json"} <= types.keys()


def test_a_source_with_no_schema_has_no_column_types(schemas_dir):
    settings = DFESettings(env="dev", schemas=SchemasSettings(schemas_dir=str(schemas_dir)))
    with pytest.raises(SchemaBuildError, match="no table of its own"):
        source_column_types(_make_source(), settings=settings)


def test_a_column_the_loader_leaves_empty_is_not_one_of_a_sources_types(schemas_dir):
    yaml_dump({"columns": [{"name": "message", "type": "text"}]}, schemas_dir / "base.yaml")
    yaml_dump(
        {
            "current": "1.0.0",
            "versions": {"1.0.0": {"select": [{"name": "message"}], "capture_json": False}},
        },
        schemas_dir / "narrow.yaml",
    )
    settings = DFESettings(env="dev", schemas=SchemasSettings(schemas_dir=str(schemas_dir)))
    source = _make_source(meta_schema="base.yaml", derived_schema="narrow.yaml")

    types = source_column_types(source, settings=settings)

    assert "_json" not in types
    assert "message" in types
