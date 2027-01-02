"""Tests for the Schema Loader v2 (schema_loader.py)."""

import contextlib

import pytest

from dfe_engine.schema.schema_loader import (
    SchemaLoader,
    SchemaLoadError,
    _resolve_profiles_dir,
    _resolve_schemas_root,
    resolve_schema_yaml_path,
)
from dfe_engine.source.models import SchemaColumn
from dfe_engine.yaml_utils import yaml_dump
from tests.unit.test_schema.conftest import requires_schemas


@pytest.fixture
def tmp_schema(tmp_path):
    """Helper to create a temporary schema YAML file."""

    def _write(columns: list[dict], filename: str = "schema.yaml"):
        path = tmp_path / filename
        yaml_dump({"columns": columns}, path)
        return path

    return _write


@pytest.fixture
def tmp_versioned_schema(tmp_path):
    """Helper to create a versioned schema YAML file."""

    def _write(data: dict, filename: str = "versioned.yaml"):
        path = tmp_path / filename
        yaml_dump(data, path)
        return path

    return _write


# -- load_columns ----------------------------------------------------


class TestLoadColumns:
    def test_load_basic(self, tmp_schema):
        path = tmp_schema(
            [
                {"name": "user_name", "type": "string", "use_case": "dimension"},
                {"name": "message", "type": "text", "use_case": "word_search"},
            ]
        )
        columns = SchemaLoader.load_columns(path)
        assert len(columns) == 2
        assert all(isinstance(c, SchemaColumn) for c in columns)
        assert columns[0].name == "user_name"
        assert columns[0].type == "string"
        assert columns[0].use_case == "dimension"
        assert columns[1].name == "message"

    def test_load_with_attributes(self, tmp_schema):
        path = tmp_schema(
            [
                {"name": "x", "type": "string", "attribute": ["lowcardinality", "not_null"]},
            ]
        )
        columns = SchemaLoader.load_columns(path)
        assert columns[0].attribute == ["lowcardinality", "not_null"]

    def test_load_with_all_fields(self, tmp_schema):
        path = tmp_schema(
            [
                {
                    "name": "ts",
                    "type": "timestamp",
                    "default": "now64(3)",
                    "order": 0,
                    "expr": "@generated: now64(3)",
                    "comment": "Insertion timestamp",
                }
            ]
        )
        col = SchemaLoader.load_columns(path)[0]
        assert col.default == "now64(3)"
        assert col.order == 0
        assert col.expr == "@generated: now64(3)"
        assert col.comment == "Insertion timestamp"

    def test_load_with_ch_override(self, tmp_schema):
        path = tmp_schema(
            [
                {"name": "status", "type": "integer", "ch_override": "UInt16"},
            ]
        )
        col = SchemaLoader.load_columns(path)[0]
        assert col.ch_override == "UInt16"

    def test_file_not_found(self):
        with pytest.raises(SchemaLoadError, match="not found"):
            SchemaLoader.load_columns("/nonexistent/path.yaml")

    def test_missing_columns_key(self, tmp_path):
        path = tmp_path / "bad.yaml"
        yaml_dump({"other": "data"}, path)
        with pytest.raises(SchemaLoadError, match=r"columns.*versions"):
            SchemaLoader.load_columns(path)

    @pytest.mark.parametrize(
        ("doc", "match"),
        [
            ({"current": ["1"], "versions": {"1": {"columns": []}}}, "is not a version"),
            ({"current": "1", "versions": {"1": {"columns": None}}}, "is not a list"),
            ({"columns": None}, "is not a list"),
        ],
        ids=["current-list", "blank-columns", "flat-blank-columns"],
    )
    def test_a_version_entry_of_the_wrong_shape_is_refused(self, tmp_versioned_schema, doc, match):
        with pytest.raises(SchemaLoadError, match=match):
            SchemaLoader.load_version_entry(tmp_versioned_schema(doc))

    def test_blank_versions_beside_columns_read_as_none(self, tmp_versioned_schema):
        columns = [{"name": "a", "type": "string"}]
        path = tmp_versioned_schema({"versions": None, "columns": columns})

        assert SchemaLoader.load_raw_columns(path) == columns

    def test_invalid_column_data(self, tmp_schema):
        path = tmp_schema(
            [
                "not a dict",
            ]
        )
        with pytest.raises(SchemaLoadError, match="must be a dict"):
            SchemaLoader.load_columns(path)

    def test_invalid_column_schema(self, tmp_schema):
        path = tmp_schema(
            [
                {"name": "x"},  # missing required 'type' field
            ]
        )
        with pytest.raises(SchemaLoadError, match="Invalid column"):
            SchemaLoader.load_columns(path)


# -- load_profile ----------------------------------------------------


class TestLoadProfile:
    @pytest.mark.parametrize(
        "traversal",
        [
            "../../../../tmp/evil",
            "common-header/../../../tmp/evil",
            "..\\..\\tmp\\evil",
        ],
    )
    def test_a_profile_ref_cannot_climb_out_of_the_profiles_directory(self, traversal):
        """header.type is API-writable and is joined onto a directory.

        Without this it reads any YAML the pod can see: the resolver used to
        return .../common-header/../../../../tmp/evil.yaml verbatim.
        """
        from dfe_engine.schema.schema_loader import _resolve_profile_yaml_path

        with pytest.raises(SchemaLoadError, match="must not contain"):
            _resolve_profile_yaml_path(traversal)

    @pytest.fixture
    def schemas_tree(self, tmp_path, monkeypatch):
        """A complete schemas tree under DFE_ENGINE_SCHEMAS_DIR, an outside file and a symlink to it."""
        root = tmp_path / "schemas"
        header = root / "common-header"
        header.mkdir(parents=True)
        (root / "manifest.yaml").write_text("{}\n", encoding="utf-8")
        (header / "minimal.yaml").write_text("columns: []\n", encoding="utf-8")
        outside = tmp_path / "outside.yaml"
        outside.write_text("columns: []\n", encoding="utf-8")
        (header / "escape.yaml").symlink_to(outside)
        monkeypatch.setenv("DFE_ENGINE_SCHEMAS_DIR", str(root))
        return root

    @pytest.mark.parametrize("ref", ["minimal", "minimal.yaml", "common-header/minimal"])
    def test_a_normal_profile_ref_resolves_inside_the_tree(self, schemas_tree, ref):
        from dfe_engine.schema.schema_loader import _resolve_profile_yaml_path

        expected = (schemas_tree / "common-header" / "minimal.yaml").resolve()
        assert _resolve_profile_yaml_path(ref) == expected

    @pytest.mark.parametrize("ref", ["escape", "common-header/escape"])
    @pytest.mark.parametrize("explicit_dir", [False, True])
    def test_a_symlink_out_of_the_tree_is_refused(self, schemas_tree, ref, explicit_dir):
        from dfe_engine.schema.schema_loader import _resolve_profile_yaml_path

        profiles_dir = schemas_tree / "common-header" if explicit_dir else None
        with pytest.raises(SchemaLoadError, match=r"'.*escape' resolves outside"):
            _resolve_profile_yaml_path(ref, profiles_dir)

    @pytest.mark.parametrize("ref", ["/etc/passwd", "//etc/passwd", "\\etc\\passwd"])
    @pytest.mark.parametrize("explicit_dir", [False, True])
    def test_an_absolute_looking_ref_stays_inside_the_tree(self, schemas_tree, ref, explicit_dir):
        """A leading separator is dropped, so the ref is rebuilt under the tree, never at /etc."""
        from dfe_engine.schema.schema_loader import _resolve_profile_yaml_path

        profiles_dir = schemas_tree / "common-header" if explicit_dir else None
        resolved = _resolve_profile_yaml_path(ref, profiles_dir)
        assert resolved.is_relative_to(schemas_tree.resolve())
        assert not resolved.exists()

    def test_load_timeseries(self):
        columns = SchemaLoader.load_profile("timeseries")
        names = [c.name for c in columns]
        assert "_timestamp_load" in names
        assert "_timestamp" in names
        assert "_org_id" in names
        assert "_source" in names
        assert "_raw" in names
        assert "_json" in names
        assert "_tags" in names

    def test_load_minimal(self):
        columns = SchemaLoader.load_profile("minimal")
        names = [c.name for c in columns]
        assert "_timestamp_load" in names
        assert "_timestamp" in names
        assert "_org_id" in names
        assert "_uuid" in names
        # minimal should NOT have _raw, _json, _tags, _source
        assert "_raw" not in names
        assert "_source" not in names

    def test_load_minimal_registry_path(self):
        columns = SchemaLoader.load_profile("common-header/minimal", profile_version="1.0.0")
        names = [c.name for c in columns]
        assert "_json" in names
        assert "_uuid" in names

    @pytest.mark.parametrize(
        "profile_name",
        [
            "common-header/timeseries.yml",
            "common-header/timeseries.yaml",
            "timeseries.yml",
        ],
    )
    def test_load_profile_strips_yaml_suffix(self, tmp_path, monkeypatch, profile_name):
        """header.type may be stored as a filename, including .yml.

        The resolver used to append .yaml blindly, so
        common-header/timeseries.yml looked for timeseries.yml.yaml.
        """
        header_dir = tmp_path / "common-header"
        header_dir.mkdir()
        yaml_dump(
            {"columns": [{"name": "_from_yml_ref", "type": "string"}]},
            header_dir / "timeseries.yaml",
        )
        monkeypatch.setenv("DFE_ENGINE_SCHEMAS_DIR", str(tmp_path))

        columns = SchemaLoader.load_profile(profile_name)
        assert [c.name for c in columns] == ["_from_yml_ref"]

    def test_custom_profiles_dir_strips_yml_suffix(self, tmp_path):
        yaml_dump(
            {"columns": [{"name": "x", "type": "string"}]},
            tmp_path / "custom.yaml",
        )
        columns = SchemaLoader.load_profile("custom.yml", profiles_dir=tmp_path)
        assert len(columns) == 1
        assert columns[0].name == "x"

    def test_load_passthrough(self):
        columns = SchemaLoader.load_profile("passthrough")
        names = [c.name for c in columns]
        assert "_timestamp_load" in names
        assert "_uuid" in names
        assert "_org_id" in names
        assert "_json" in names
        # passthrough should NOT have _timestamp, _raw, _source
        assert "_timestamp" not in names
        assert "_raw" not in names
        assert "_source" not in names

    def test_profile_not_found(self):
        with pytest.raises(SchemaLoadError, match="not found"):
            SchemaLoader.load_profile("nonexistent_profile")

    @pytest.mark.parametrize(
        "profile_name", ["", "   ", "common-header", "common-header/", ".yml", ".yaml"]
    )
    def test_blank_profile_name_is_not_resolved_as_dot_yaml(self, profile_name):
        """An empty header.type must not look for a file named '.yaml'."""
        with pytest.raises(SchemaLoadError, match="empty") as exc:
            SchemaLoader.load_profile(profile_name)
        assert "not found at" not in str(exc.value)

    def test_custom_profiles_dir(self, tmp_path):
        yaml_dump(
            {"columns": [{"name": "x", "type": "string"}]},
            tmp_path / "custom.yaml",
        )
        columns = SchemaLoader.load_profile("custom", profiles_dir=tmp_path)
        assert len(columns) == 1
        assert columns[0].name == "x"

    def test_timeseries_order_fields(self):
        columns = SchemaLoader.load_profile("timeseries")
        ordered = sorted((c for c in columns if c.order is not None), key=lambda c: c.order or 0)
        assert [c.name for c in ordered][:2] == ["_timestamp_load", "_timestamp"]


# -- resolve_schema_yaml_path ----------------------------------------


class TestResolveSchemaYamlPath:
    def test_a_directory_at_the_unsuffixed_path_does_not_shadow_the_yaml_file(self, tmp_path):
        """meta/test/test can be a directory (parent of nested schemas) AND a file.

        exists() is true for directories, so the resolver used to return the
        directory and yaml_load failed with 'Is a directory'.
        """
        dest_dir = tmp_path / "meta" / "test" / "test"
        dest_dir.mkdir(parents=True)
        yaml_file = tmp_path / "meta" / "test" / "test.yaml"
        yaml_dump({"columns": [{"name": "tags_marker", "type": "string"}]}, yaml_file)

        resolved = resolve_schema_yaml_path(tmp_path, "meta/test/test")
        assert resolved == yaml_file
        assert resolved.is_file()

    def test_yaml_suffix_is_appended_when_only_the_file_exists(self, tmp_path):
        yaml_file = tmp_path / "meta" / "aws" / "cloudtrail.yaml"
        yaml_file.parent.mkdir(parents=True)
        yaml_file.write_text("columns: []\n")
        resolved = resolve_schema_yaml_path(tmp_path, "meta/aws/cloudtrail")
        assert resolved == yaml_file


# -- apply_derived_schema --------------------------------------------


def _derived(tmp_versioned_schema, select: list[dict], **version_keys):
    """Write a derived schema selecting ``select`` from its base."""
    block = {"date": "2026-09-21", "summary": "subset", "select": select, **version_keys}
    return tmp_versioned_schema(
        {"base": "meta/example", "current": "1.0.0", "versions": {"1.0.0": block}},
        filename="derived.yaml",
    )


ABC = [
    SchemaColumn(name="a", type="string", expr="@source: a.path", use_case="dimension"),
    SchemaColumn(name="b", type="string"),
    SchemaColumn(name="c", type="integer"),
]


PROMOTED = SchemaColumn(
    name="p",
    type="string",
    expr="@source: probe.p",
    use_case="exact_match",
    field_type="promoted",
)


class TestApplyDerived:
    def test_narrows_the_base_to_the_selection(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "a"}, {"name": "c"}])
        result = SchemaLoader.apply_derived_schema(ABC, path)
        assert [c.name for c in result] == ["a", "c"]

    def test_the_selection_order_wins(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "c"}, {"name": "a"}])
        result = SchemaLoader.apply_derived_schema(ABC, path)
        assert [c.name for c in result] == ["c", "a"]

    def test_index_overrides_the_use_case(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "a", "index": "exact_match"}])
        result = SchemaLoader.apply_derived_schema(ABC, path)
        assert result[0].use_case == "exact_match"

    def test_index_none_keeps_the_column_and_drops_the_index(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "a", "index": "none"}])
        result = SchemaLoader.apply_derived_schema(ABC, path)
        assert result[0].name == "a"
        assert result[0].use_case is None

    @pytest.mark.parametrize("declared", ["low", "high"])
    def test_cardinality_overrides_the_base(self, tmp_versioned_schema, declared):
        base = SchemaColumn(
            name="a", type="string", use_case="dimension", attribute=["lowcardinality"]
        )
        path = _derived(tmp_versioned_schema, [{"name": "a", "cardinality": declared}])
        (column,) = SchemaLoader.apply_derived_schema([base], path)
        assert (column.declared_cardinality, column.use_case) == (declared, "dimension")

    @pytest.mark.parametrize("blank", [None, ""])
    def test_a_blank_cardinality_keeps_the_base_columns(self, tmp_versioned_schema, blank):
        base = SchemaColumn(name="a", type="string", cardinality="high")
        path = _derived(tmp_versioned_schema, [{"name": "a", "cardinality": blank}])
        (column,) = SchemaLoader.apply_derived_schema([base], path)
        assert column.declared_cardinality == "high"

    @pytest.mark.parametrize(
        ("base", "taken"),
        [
            ({"type": "integer"}, False),
            ({"type": "string", "ch_override": "Array(String)"}, False),
            ({"type": "string", "ch_override": "Nullable(FixedString(16))"}, True),
            ({"type": "uuid"}, True),
        ],
    )
    def test_low_goes_only_where_clickhouse_takes_it(self, tmp_versioned_schema, base, taken):
        path = _derived(tmp_versioned_schema, [{"name": "a", "cardinality": "low"}])
        with contextlib.nullcontext() if taken else pytest.raises(SchemaLoadError, match="a UUID"):
            SchemaLoader.apply_derived_schema([SchemaColumn(name="a", **base)], path)

    def test_an_unknown_cardinality_is_refused(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "a", "cardinality": "few"}])
        with pytest.raises(SchemaLoadError, match="Valid: low, high, unknown"):
            SchemaLoader.apply_derived_schema(ABC, path)

    def test_expr_resolves_from_the_base(self, tmp_versioned_schema):
        # expr is the directive dfe-loader reads out of the column comment, so
        # a selection must carry it through untouched.
        path = _derived(tmp_versioned_schema, [{"name": "a", "index": "range"}])
        result = SchemaLoader.apply_derived_schema(ABC, path)
        assert result[0].expr == "@source: a.path"

    def test_a_promoted_base_column_rides_along_after_the_selection(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "c"}, {"name": "a"}])

        result = SchemaLoader.apply_derived_schema([*ABC, PROMOTED], path)

        assert [c.name for c in result] == ["c", "a", "p"]
        assert result[-1].use_case == "exact_match"

    def test_a_promoted_column_the_selection_names_is_taken_once_with_its_index(
        self, tmp_versioned_schema
    ):
        path = _derived(tmp_versioned_schema, [{"name": "p", "index": "none"}, {"name": "a"}])

        result = SchemaLoader.apply_derived_schema([*ABC, PROMOTED], path)

        assert [c.name for c in result] == ["p", "a"]
        assert result[0].use_case is None

    def test_a_name_the_base_does_not_define_is_refused(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "nope"}])
        with pytest.raises(SchemaLoadError, match="does not define"):
            SchemaLoader.apply_derived_schema(ABC, path)

    def test_overriding_type_is_refused(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "a", "type": "integer"}])
        with pytest.raises(SchemaLoadError, match="resolves from the base"):
            SchemaLoader.apply_derived_schema(ABC, path)

    def test_a_missing_file_is_refused(self, tmp_path):
        with pytest.raises(SchemaLoadError, match="not found"):
            SchemaLoader.apply_derived_schema(ABC, tmp_path / "missing.yaml")

    def test_a_name_that_is_not_text_is_refused(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": ["a"]}])
        with pytest.raises(SchemaLoadError, match="needs a 'name'"):
            SchemaLoader.apply_derived_schema(ABC, path)

    def test_an_empty_selection_is_refused(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [])
        with pytest.raises(SchemaLoadError, match="non-empty 'select'"):
            SchemaLoader.apply_derived_schema(ABC, path)


class TestDerivedCapture:
    def test_the_safety_net_is_on_unless_asked(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "a"}])
        assert SchemaLoader.load_derived_capture(path) == {
            "capture_json": True,
            "capture_raw": True,
        }

    def test_stage_three_turns_it_off(self, tmp_versioned_schema):
        path = _derived(
            tmp_versioned_schema,
            [{"name": "a"}],
            capture_json=False,
            capture_raw=False,
        )
        assert SchemaLoader.load_derived_capture(path) == {
            "capture_json": False,
            "capture_raw": False,
        }

    def test_a_non_boolean_switch_is_refused(self, tmp_versioned_schema):
        path = _derived(tmp_versioned_schema, [{"name": "a"}], capture_json="no")
        with pytest.raises(SchemaLoadError, match="must be true or false"):
            SchemaLoader.load_derived_capture(path)


# -- apply_additional_fields -----------------------------------------


class TestApplyAdditional:
    def test_append_new_columns(self, tmp_schema):
        base = [SchemaColumn(name="x", type="string")]
        additional_path = tmp_schema(
            [
                {"name": "y", "type": "integer"},
                {"name": "z", "type": "boolean"},
            ],
            filename="additional.yaml",
        )

        result = SchemaLoader.apply_additional_fields(base, additional_path)
        assert len(result) == 3
        assert [c.name for c in result] == ["x", "y", "z"]

    def test_override_existing_on_conflict(self, tmp_schema):
        base = [SchemaColumn(name="x", type="string")]
        additional_path = tmp_schema(
            [
                {"name": "x", "type": "text", "use_case": "word_search"},
            ],
            filename="additional.yaml",
        )

        result = SchemaLoader.apply_additional_fields(base, additional_path)
        assert len(result) == 1
        assert result[0].type == "text"
        assert result[0].use_case == "word_search"

    def test_missing_additional_returns_base(self, tmp_path):
        base = [SchemaColumn(name="x", type="string")]
        result = SchemaLoader.apply_additional_fields(base, tmp_path / "missing.yaml")
        assert result == base


# -- compose ---------------------------------------------------------


class TestCompose:
    def test_profile_columns_first(self):
        profile = [
            SchemaColumn(name="_ts", type="timestamp"),
            SchemaColumn(name="_org", type="string"),
        ]
        source = [
            SchemaColumn(name="user_name", type="string"),
            SchemaColumn(name="message", type="text"),
        ]
        result = SchemaLoader.compose(profile, source)
        assert [c.name for c in result] == ["_ts", "_org", "user_name", "message"]

    def test_duplicate_dropped(self):
        profile = [SchemaColumn(name="_org", type="string")]
        source = [
            SchemaColumn(name="_org", type="text"),  # duplicate -- should be dropped
            SchemaColumn(name="data", type="string"),
        ]
        result = SchemaLoader.compose(profile, source)
        assert len(result) == 2
        assert result[0].name == "_org"
        assert result[0].type == "string"  # profile value wins
        assert result[1].name == "data"


# -- validate_columns ------------------------------------------------


class TestValidateColumns:
    def test_valid_columns(self):
        from dfe_engine.source.type_registry import TypeRegistry

        registry = TypeRegistry.default()
        columns = [
            SchemaColumn(name="x", type="string", use_case="dimension"),
            SchemaColumn(name="y", type="integer"),
        ]
        errors = SchemaLoader.validate_columns(columns, registry)
        assert errors == []

    def test_duplicate_names(self):
        from dfe_engine.source.type_registry import TypeRegistry

        registry = TypeRegistry.default()
        columns = [
            SchemaColumn(name="x", type="string"),
            SchemaColumn(name="x", type="integer"),
        ]
        errors = SchemaLoader.validate_columns(columns, registry)
        assert any("Duplicate" in e for e in errors)

    def test_invalid_use_case(self):
        from dfe_engine.source.type_registry import TypeRegistry

        registry = TypeRegistry.default()
        columns = [
            SchemaColumn(name="x", type="integer", use_case="word_search"),
        ]
        errors = SchemaLoader.validate_columns(columns, registry)
        assert len(errors) > 0

    @pytest.mark.parametrize(
        ("name", "refused"),
        [
            ("has space", True),
            ("a`b", True),
            ("a'b", True),
            ("f(x)", True),
            ("a;b", True),
            ("event.action", False),
            ("app-type", False),
        ],
    )
    def test_a_column_name_unusable_in_ddl_is_refused_by_name(self, name: str, refused: bool):
        """The renderer refuses such a name, so a source definition is refused before it gets there."""
        from dfe_engine.source.type_registry import TypeRegistry

        errors = SchemaLoader.validate_columns(
            [SchemaColumn(name=name, type="string")], TypeRegistry.default()
        )
        named = [e for e in errors if e.startswith(f"Column {name!r}: not a usable ClickHouse")]
        assert bool(named) is refused


# -- Package resolution --------------------------------------------


@requires_schemas
class TestPackageResolution:
    """Test profile resolution chain: env var -> dfe-schemas package -> image seed."""

    def test_resolve_profiles_dir_finds_the_package(self):
        """With the package installed, resolution returns its common-header."""

        resolved = _resolve_profiles_dir()
        assert resolved.is_dir()
        # Should contain timeseries.yaml
        assert (resolved / "timeseries.yaml").exists()

    def test_resolve_schemas_root(self):
        """Should find the dfe-schemas package root."""

        root = _resolve_schemas_root()
        # In the test environment, the dfe-schemas package is installed
        if root is not None:
            assert root.is_dir()
            assert (root / "common-header").is_dir()

    def test_env_var_override(self, tmp_path, monkeypatch):
        """DFE_ENGINE_SCHEMAS_DIR env var should override the package."""
        # Create a custom schemas dir with common-header
        header_dir = tmp_path / "common-header"
        header_dir.mkdir()
        yaml_dump(
            {"columns": [{"name": "_custom", "type": "string"}]},
            header_dir / "custom_profile.yaml",
        )
        monkeypatch.setenv("DFE_ENGINE_SCHEMAS_DIR", str(tmp_path))

        columns = SchemaLoader.load_profile("custom_profile")
        assert len(columns) == 1
        assert columns[0].name == "_custom"

    def test_env_var_profiles_dir_resolution(self, tmp_path, monkeypatch):
        """DFE_ENGINE_SCHEMAS_DIR should be checked for common-header subdir."""
        header_dir = tmp_path / "common-header"
        header_dir.mkdir()
        yaml_dump(
            {"columns": [{"name": "_ts", "type": "timestamp"}]},
            header_dir / "timeseries.yaml",
        )
        monkeypatch.setenv("DFE_ENGINE_SCHEMAS_DIR", str(tmp_path))

        resolved = _resolve_profiles_dir()
        assert resolved == header_dir

    def test_explicit_profiles_dir_wins(self, tmp_path):
        """Explicit profiles_dir argument should skip resolution chain."""
        yaml_dump(
            {"columns": [{"name": "explicit", "type": "string"}]},
            tmp_path / "test.yaml",
        )
        columns = SchemaLoader.load_profile("test", profiles_dir=tmp_path)
        assert columns[0].name == "explicit"

    def test_no_schemas_tree_is_an_error_not_a_fallback(self, monkeypatch, tmp_path):
        def no_package_root():
            return None

        monkeypatch.delenv("DFE_ENGINE_SCHEMAS_DIR", raising=False)
        monkeypatch.setenv("DFE_ENGINE_SCHEMAS_SEED_DIR", str(tmp_path / "no-seed"))
        monkeypatch.setattr(
            "dfe_engine.schema.schema_loader._resolve_package_schemas_root", no_package_root
        )

        with pytest.raises(SchemaLoadError, match="common-header"):
            _resolve_profiles_dir()


# -- Version tree ---------------------------------------------------


class TestVersionTree:
    """Test version tree schema loading (versions.<ver>.columns)."""

    def test_load_current_default(self, tmp_versioned_schema):
        """When no version specified, uses file's current marker."""
        path = tmp_versioned_schema(
            {
                "current": "1.0.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-01-15",
                        "type": "model",
                        "summary": "Initial",
                        "columns": [
                            {"name": "a", "type": "string"},
                            {"name": "b", "type": "integer"},
                        ],
                    },
                },
            }
        )
        columns = SchemaLoader.load_columns(path)
        assert [c.name for c in columns] == ["a", "b"]

    def test_explicit_version_overrides_current(self, tmp_versioned_schema):
        """Explicit version arg selects a different version snapshot."""
        path = tmp_versioned_schema(
            {
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-01-15",
                        "type": "model",
                        "summary": "Initial",
                        "columns": [
                            {"name": "a", "type": "string"},
                        ],
                    },
                    "2.0.0": {
                        "date": "2026-03-02",
                        "type": "addition",
                        "summary": "Added b",
                        "columns": [
                            {"name": "a", "type": "string"},
                            {"name": "b", "type": "integer"},
                        ],
                    },
                },
            }
        )
        # Default (current=2.0.0): a, b
        cols = SchemaLoader.load_columns(path)
        assert [c.name for c in cols] == ["a", "b"]

        # Pin to 1.0.0: just a
        cols = SchemaLoader.load_columns(path, version="1.0.0")
        assert [c.name for c in cols] == ["a"]

    def test_dropped_column_between_versions(self, tmp_versioned_schema):
        """A column present in v1 can be absent in v2."""
        path = tmp_versioned_schema(
            {
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-01-15",
                        "type": "model",
                        "summary": "Initial with legacy",
                        "columns": [
                            {"name": "a", "type": "string"},
                            {"name": "legacy", "type": "text"},
                        ],
                    },
                    "2.0.0": {
                        "date": "2026-03-02",
                        "type": "model",
                        "summary": "Removed legacy",
                        "columns": [
                            {"name": "a", "type": "string"},
                        ],
                    },
                },
            }
        )
        v1 = SchemaLoader.load_columns(path, version="1.0.0")
        assert [c.name for c in v1] == ["a", "legacy"]

        v2 = SchemaLoader.load_columns(path, version="2.0.0")
        assert [c.name for c in v2] == ["a"]

    def test_changed_column_type_between_versions(self, tmp_versioned_schema):
        """A column's type can change between versions."""
        path = tmp_versioned_schema(
            {
                "current": "2.0.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-01-15",
                        "type": "model",
                        "columns": [
                            {"name": "_raw", "type": "text", "use_case": "substring_search"},
                        ],
                    },
                    "2.0.0": {
                        "date": "2026-03-02",
                        "type": "model",
                        "columns": [
                            {"name": "_raw", "type": "string"},
                        ],
                    },
                },
            }
        )
        v1 = SchemaLoader.load_columns(path, version="1.0.0")
        assert v1[0].type == "text"
        assert v1[0].use_case == "substring_search"

        v2 = SchemaLoader.load_columns(path, version="2.0.0")
        assert v2[0].type == "string"
        assert v2[0].use_case is None

    def test_multi_version_history(self, tmp_versioned_schema):
        """Full lifecycle across 3 versions."""
        path = tmp_versioned_schema(
            {
                "current": "3.0.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-01-15",
                        "type": "model",
                        "columns": [
                            {"name": "a", "type": "string"},
                            {"name": "b", "type": "integer"},
                        ],
                    },
                    "2.0.0": {
                        "date": "2026-02-15",
                        "type": "addition",
                        "columns": [
                            {"name": "a", "type": "string"},
                            {"name": "b", "type": "integer"},
                            {"name": "c", "type": "boolean"},
                        ],
                    },
                    "3.0.0": {
                        "date": "2026-03-15",
                        "type": "model",
                        "summary": "Replaced b with b_new, added c",
                        "columns": [
                            {"name": "a", "type": "string"},
                            {"name": "b_new", "type": "float"},
                            {"name": "c", "type": "boolean"},
                        ],
                    },
                },
            }
        )
        v1 = SchemaLoader.load_columns(path, version="1.0.0")
        assert [c.name for c in v1] == ["a", "b"]

        v2 = SchemaLoader.load_columns(path, version="2.0.0")
        assert [c.name for c in v2] == ["a", "b", "c"]

        v3 = SchemaLoader.load_columns(path, version="3.0.0")
        assert [c.name for c in v3] == ["a", "b_new", "c"]

    def test_version_not_found_raises(self, tmp_versioned_schema):
        """Requesting a nonexistent version raises SchemaLoadError."""
        path = tmp_versioned_schema(
            {
                "current": "1.0.0",
                "versions": {
                    "1.0.0": {
                        "columns": [{"name": "a", "type": "string"}],
                    },
                },
            }
        )
        with pytest.raises(SchemaLoadError, match=r"Version '9\.9\.9' not found"):
            SchemaLoader.load_columns(path, version="9.9.9")

    def test_version_missing_columns_key_raises(self, tmp_versioned_schema):
        """Version entry without columns raises SchemaLoadError."""
        path = tmp_versioned_schema(
            {
                "current": "1.0.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-01-15",
                        "type": "model",
                        # no columns key!
                    },
                },
            }
        )
        with pytest.raises(SchemaLoadError, match="must contain a 'columns' key"):
            SchemaLoader.load_columns(path)

    def test_unversioned_flat_file_still_works(self, tmp_schema):
        """Files without version tree return all columns (backward compat)."""
        path = tmp_schema(
            [
                {"name": "x", "type": "string"},
                {"name": "y", "type": "integer"},
            ]
        )
        columns = SchemaLoader.load_columns(path)
        assert len(columns) == 2

    def test_load_profile_with_version(self, tmp_path):
        """load_profile passes version through to load_columns."""
        yaml_dump(
            {
                "current": "1.1.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-01-15",
                        "columns": [{"name": "a", "type": "string"}],
                    },
                    "1.1.0": {
                        "date": "2026-02-15",
                        "columns": [
                            {"name": "a", "type": "string"},
                            {"name": "b", "type": "string"},
                        ],
                    },
                },
            },
            tmp_path / "test_profile.yaml",
        )
        # Default (current=1.1.0): both columns
        cols = SchemaLoader.load_profile("test_profile", profiles_dir=tmp_path)
        assert [c.name for c in cols] == ["a", "b"]

        # Pin to 1.0.0: only a
        cols = SchemaLoader.load_profile(
            "test_profile", profiles_dir=tmp_path, profile_version="1.0.0"
        )
        assert [c.name for c in cols] == ["a"]

    def test_shipped_profiles_have_version_tree(self):
        """All shipped profiles should have current marker and version tree."""
        for profile in ("timeseries", "minimal", "passthrough"):
            meta = SchemaLoader.load_version_metadata(_resolve_profiles_dir() / f"{profile}.yaml")
            assert "current" in meta, f"Profile '{profile}' missing 'current' marker"
            assert "versions" in meta, f"Profile '{profile}' missing 'versions' dict"

    def test_each_version_has_date(self):
        """Each version entry should have a date."""
        for profile in ("timeseries", "minimal", "passthrough"):
            meta = SchemaLoader.load_version_metadata(_resolve_profiles_dir() / f"{profile}.yaml")
            for ver, entry in meta["versions"].items():
                assert "date" in entry, f"Version '{ver}' in profile '{profile}' missing 'date'"


# -- load_version_metadata ------------------------------------------


class TestLoadVersionMetadata:
    def test_versioned_file(self, tmp_versioned_schema):
        path = tmp_versioned_schema(
            {
                "current": "1.2.0",
                "versions": {
                    "1.0.0": {
                        "date": "2026-01-15",
                        "type": "model",
                        "summary": "Initial",
                        "columns": [{"name": "a", "type": "string"}],
                    },
                    "1.2.0": {
                        "date": "2026-03-02",
                        "type": "addition",
                        "summary": "Added field",
                        "columns": [
                            {"name": "a", "type": "string"},
                            {"name": "b", "type": "string"},
                        ],
                    },
                },
            }
        )
        meta = SchemaLoader.load_version_metadata(path)
        assert meta["current"] == "1.2.0"
        assert "1.0.0" in meta["versions"]
        assert "1.2.0" in meta["versions"]
        assert meta["versions"]["1.2.0"]["type"] == "addition"
        # columns should be stripped from metadata output
        assert "columns" not in meta["versions"]["1.0.0"]
        assert "columns" not in meta["versions"]["1.2.0"]

    def test_unversioned_file(self, tmp_schema):
        path = tmp_schema([{"name": "x", "type": "string"}])
        meta = SchemaLoader.load_version_metadata(path)
        assert meta == {}

    def test_file_not_found(self):
        with pytest.raises(SchemaLoadError, match="not found"):
            SchemaLoader.load_version_metadata("/nonexistent/path.yaml")


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("- a\n", id="list-document"),
        pytest.param("just text\n", id="scalar-document"),
        pytest.param("current: '1.0.0'\nversions:\n", id="blank-versions"),
        pytest.param("current: '1.0.0'\nversions: [a]\n", id="list-versions"),
        pytest.param("current: '1.0.0'\nversions:\n  '1.0.0':\n", id="blank-version"),
        pytest.param("current: '1.0.0'\nversions:\n  '1.0.0': {columns: }\n", id="blank-columns"),
        pytest.param("columns: text\n", id="scalar-columns"),
    ],
)
def test_a_wrongly_shaped_schema_file_is_a_load_error(tmp_path, content):
    path = tmp_path / "schema.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(SchemaLoadError):
        SchemaLoader.load_columns(path)
