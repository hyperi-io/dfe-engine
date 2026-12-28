"""Tests for TypeRegistry -- primitive-to-ClickHouse type resolution."""

import pytest

from dfe_engine.source.type_registry import (
    InvalidAttributeError,
    InvalidChOverrideError,
    InvalidUseCaseError,
    ResolvedType,
    TypeRegistry,
    TypeRegistryError,
    UnknownPrimitiveError,
)


@pytest.fixture
def registry() -> TypeRegistry:
    """Load the default type registry."""
    return TypeRegistry.default()


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


class TestTypeRegistryLoading:
    def test_loads_default(self, registry: TypeRegistry):
        assert len(registry.primitives) == 15

    @pytest.mark.parametrize("data", [{}, {"primitives": []}, []])
    def test_a_registry_without_a_primitives_map_is_refused(self, data):
        with pytest.raises(TypeRegistryError, match="under 'primitives'"):
            TypeRegistry(data)

    def test_all_primitives_present(self, registry: TypeRegistry):
        expected = {
            "string",
            "text",
            "integer",
            "float",
            "boolean",
            "datetime",
            "timestamp",
            "date",
            "ip",
            "uuid",
            "json",
            "geo_point",
            "enum",
            "map",
            "vector",
        }
        assert set(registry.primitives) == expected

    def test_all_use_cases_present(self, registry: TypeRegistry):
        expected = {
            "caseless_search",
            "dimension",
            "exact_match",
            "range",
            "word_search",
            "substring_search",
            "key_search",
            "similarity_search",
        }
        assert set(registry.use_cases) == expected


# ---------------------------------------------------------------------------
# Resolve -- normal primitives
# ---------------------------------------------------------------------------


class TestResolveNormal:
    def test_string_default(self, registry: TypeRegistry):
        r = registry.resolve("string")
        assert r == ResolvedType(ch_type="Nullable(String)", codec="ZSTD(1)")

    def test_text_default(self, registry: TypeRegistry):
        r = registry.resolve("text")
        assert r == ResolvedType(ch_type="Nullable(String)", codec="ZSTD(3)")

    def test_integer_default(self, registry: TypeRegistry):
        r = registry.resolve("integer")
        assert r == ResolvedType(ch_type="Nullable(Int64)", codec="ZSTD(1)")

    def test_float_default(self, registry: TypeRegistry):
        r = registry.resolve("float")
        assert r == ResolvedType(ch_type="Nullable(Float64)", codec="ZSTD(1)")

    def test_boolean_not_nullable(self, registry: TypeRegistry):
        r = registry.resolve("boolean")
        assert r == ResolvedType(ch_type="Bool", codec="LZ4")

    def test_datetime_default(self, registry: TypeRegistry):
        r = registry.resolve("datetime")
        assert r == ResolvedType(ch_type="Nullable(DateTime64(3,'UTC'))", codec="Delta, ZSTD(1)")

    def test_timestamp_not_nullable(self, registry: TypeRegistry):
        r = registry.resolve("timestamp")
        assert r == ResolvedType(ch_type="DateTime64(3,'UTC')", codec="Delta, LZ4")

    def test_date_default(self, registry: TypeRegistry):
        r = registry.resolve("date")
        assert r == ResolvedType(ch_type="Nullable(Date)", codec="Delta, ZSTD(1)")

    def test_ip_default(self, registry: TypeRegistry):
        r = registry.resolve("ip")
        assert r == ResolvedType(ch_type="Nullable(IPv6)", codec="LZ4")

    def test_uuid_no_codec(self, registry: TypeRegistry):
        r = registry.resolve("uuid")
        assert r == ResolvedType(ch_type="Nullable(UUID)", codec=None)

    def test_json_default(self, registry: TypeRegistry):
        r = registry.resolve("json")
        assert r == ResolvedType(ch_type="Nullable(JSON)", codec="ZSTD(3)")

    def test_geo_point_default(self, registry: TypeRegistry):
        r = registry.resolve("geo_point")
        assert r == ResolvedType(ch_type="Nullable(Point)", codec="ZSTD(1)")

    def test_enum_not_nullable(self, registry: TypeRegistry):
        r = registry.resolve("enum")
        assert r.ch_type == "Enum8(...)"
        assert r.codec == "ZSTD(1)"


# ---------------------------------------------------------------------------
# Resolve -- with attributes
# ---------------------------------------------------------------------------


class TestResolveAttributes:
    def test_lowcardinality(self, registry: TypeRegistry):
        r = registry.resolve("string", attributes=["lowcardinality"])
        assert r.ch_type == "LowCardinality(Nullable(String))"

    def test_lowcardinality_not_null(self, registry: TypeRegistry):
        r = registry.resolve("string", attributes=["lowcardinality", "not_null"])
        assert r.ch_type == "LowCardinality(String)"

    def test_nullable_override(self, registry: TypeRegistry):
        """Boolean is not nullable by default, but nullable attribute forces it."""
        r = registry.resolve("boolean", attributes=["nullable"])
        assert r.ch_type == "Nullable(Bool)"

    def test_not_null_override(self, registry: TypeRegistry):
        """String is nullable by default, but not_null forces non-nullable."""
        r = registry.resolve("string", attributes=["not_null"])
        assert r.ch_type == "String"

    def test_lowcardinality_integer_is_refused(self, registry: TypeRegistry):
        # ClickHouse refuses LowCardinality over a number without
        # allow_suspicious_low_cardinality_types (code 455), which DFE never sets.
        with pytest.raises(InvalidAttributeError):
            registry.resolve("integer", attributes=["lowcardinality"])


# ---------------------------------------------------------------------------
# Resolve -- with ch_override
# ---------------------------------------------------------------------------


class TestResolveChOverride:
    def test_override_verbatim(self, registry: TypeRegistry):
        r = registry.resolve("integer", ch_override="UInt16")
        assert r.ch_type == "UInt16"
        assert r.codec is None

    def test_override_with_lowcardinality(self, registry: TypeRegistry):
        r = registry.resolve("string", attributes=["lowcardinality"], ch_override="FixedString(16)")
        assert r.ch_type == "LowCardinality(FixedString(16))"
        assert r.codec is None

    def test_override_parameterised(self, registry: TypeRegistry):
        r = registry.resolve("datetime", ch_override="DateTime64(6,'UTC')")
        assert r.ch_type == "DateTime64(6,'UTC')"

    def test_override_complex(self, registry: TypeRegistry):
        r = registry.resolve("json", ch_override="Map(String,String)")
        assert r.ch_type == "Map(String,String)"

    def test_override_no_auto_nullable(self, registry: TypeRegistry):
        """ch_override disables automatic Nullable wrapping."""
        r = registry.resolve("string", ch_override="FixedString(16)")
        assert "Nullable" not in r.ch_type
        assert r.ch_type == "FixedString(16)"


# ---------------------------------------------------------------------------
# Resolve -- with use_case (validation only)
# ---------------------------------------------------------------------------


class TestResolveUseCase:
    def test_valid_use_case(self, registry: TypeRegistry):
        r = registry.resolve("string", use_case="dimension")
        assert r.ch_type == "Nullable(String)"

    def test_invalid_use_case_rejected(self, registry: TypeRegistry):
        with pytest.raises(InvalidUseCaseError, match=r"word_search.*not valid.*integer"):
            registry.resolve("integer", use_case="word_search")


# ---------------------------------------------------------------------------
# Validation -- use_case
# ---------------------------------------------------------------------------


class TestValidateUseCase:
    @pytest.mark.parametrize("primitive", ["string", "integer", "boolean", "enum", "ip", "uuid"])
    def test_dimension_valid(self, registry: TypeRegistry, primitive: str):
        registry.validate_use_case(primitive, "dimension")

    @pytest.mark.parametrize(
        "primitive", ["float", "text", "datetime", "date", "json", "geo_point"]
    )
    def test_dimension_invalid(self, registry: TypeRegistry, primitive: str):
        with pytest.raises(InvalidUseCaseError):
            registry.validate_use_case(primitive, "dimension")

    @pytest.mark.parametrize("primitive", ["string", "text"])
    def test_word_search_valid(self, registry: TypeRegistry, primitive: str):
        registry.validate_use_case(primitive, "word_search")

    @pytest.mark.parametrize("primitive", ["integer", "float", "boolean"])
    def test_word_search_invalid(self, registry: TypeRegistry, primitive: str):
        with pytest.raises(InvalidUseCaseError):
            registry.validate_use_case(primitive, "word_search")

    def test_key_search_is_only_valid_on_a_map(self, registry: TypeRegistry):
        registry.validate_use_case("map", "key_search")
        with pytest.raises(InvalidUseCaseError):
            registry.validate_use_case("string", "key_search")

    def test_similarity_search_carries_its_dimension_count(self, registry: TypeRegistry):
        registry.validate_use_case("vector", "similarity_search(768)")

    def test_similarity_search_without_its_dimension_count_is_refused(self, registry: TypeRegistry):
        with pytest.raises(InvalidUseCaseError, match="needs its dims"):
            registry.validate_use_case("vector", "similarity_search")

    def test_a_use_case_that_takes_no_argument_is_refused_one(self, registry: TypeRegistry):
        with pytest.raises(InvalidUseCaseError, match="takes no argument"):
            registry.validate_use_case("string", "word_search(3)")

    def test_a_malformed_use_case_is_refused(self, registry: TypeRegistry):
        with pytest.raises(InvalidUseCaseError, match="integer"):
            registry.validate_use_case("vector", "similarity_search(large)")

    @pytest.mark.parametrize(
        "primitive", ["integer", "float", "datetime", "timestamp", "date", "ip"]
    )
    def test_range_valid(self, registry: TypeRegistry, primitive: str):
        registry.validate_use_case(primitive, "range")

    @pytest.mark.parametrize("primitive", ["string", "text", "boolean", "json"])
    def test_range_invalid(self, registry: TypeRegistry, primitive: str):
        with pytest.raises(InvalidUseCaseError):
            registry.validate_use_case(primitive, "range")

    @pytest.mark.parametrize("primitive", ["string", "uuid"])
    def test_exact_match_valid(self, registry: TypeRegistry, primitive: str):
        registry.validate_use_case(primitive, "exact_match")

    def test_unknown_primitive(self, registry: TypeRegistry):
        with pytest.raises(UnknownPrimitiveError):
            registry.validate_use_case("nonexistent", "dimension")

    def test_unknown_use_case(self, registry: TypeRegistry):
        with pytest.raises(InvalidUseCaseError, match="Unknown use case"):
            registry.validate_use_case("string", "nonexistent")


# ---------------------------------------------------------------------------
# Validation -- attribute
# ---------------------------------------------------------------------------


class TestValidateAttribute:
    @pytest.mark.parametrize("primitive", ["string", "text"])
    def test_lowcardinality_valid(self, registry: TypeRegistry, primitive: str):
        registry.validate_attribute(primitive, "lowcardinality")

    @pytest.mark.parametrize(
        "primitive",
        ["json", "geo_point", "boolean", "uuid", "enum", "integer", "float", "date", "ip"],
    )
    def test_lowcardinality_invalid(self, registry: TypeRegistry, primitive: str):
        with pytest.raises(InvalidAttributeError):
            registry.validate_attribute(primitive, "lowcardinality")

    @pytest.mark.parametrize("primitive", ["string", "integer", "boolean", "json"])
    def test_nullable_valid_for_all(self, registry: TypeRegistry, primitive: str):
        registry.validate_attribute(primitive, "nullable")

    @pytest.mark.parametrize("primitive", ["string", "integer", "boolean", "json"])
    def test_materialized_valid_for_all(self, registry: TypeRegistry, primitive: str):
        registry.validate_attribute(primitive, "materialized")

    def test_unknown_attribute(self, registry: TypeRegistry):
        with pytest.raises(InvalidAttributeError, match="Unknown attribute"):
            registry.validate_attribute("string", "nonexistent")

    def test_unknown_primitive(self, registry: TypeRegistry):
        with pytest.raises(UnknownPrimitiveError):
            registry.validate_attribute("nonexistent", "nullable")


# ---------------------------------------------------------------------------
# Validation -- ch_override
# ---------------------------------------------------------------------------


class TestValidateChOverride:
    @pytest.mark.parametrize(
        "override",
        [
            "Int8",
            "Int16",
            "Int32",
            "Int64",
            "Int128",
            "Int256",
            "UInt8",
            "UInt16",
            "UInt32",
            "UInt64",
            "Float32",
            "Float64",
            "String",
            "Bool",
            "Date",
            "Date32",
            "DateTime",
            "IPv4",
            "IPv6",
            "UUID",
            "JSON",
            "Point",
            "Ring",
            "Polygon",
            "MultiPolygon",
            "Dynamic",
        ],
    )
    def test_exact_types(self, registry: TypeRegistry, override: str):
        registry.validate_ch_override(override)

    @pytest.mark.parametrize(
        "override",
        [
            "FixedString(16)",
            "DateTime64(3)",
            "DateTime64(6,'UTC')",
            "Decimal(10,2)",
            "Decimal32(4)",
            "Decimal64(8)",
            "Decimal128(18)",
            "Enum8('a'=1,'b'=2)",
            "Enum16('x'=1)",
            "Array(String)",
            "Map(String,Int64)",
            "Tuple(String,Int64,Float64)",
            "Nested(key String, value String)",
            "AggregateFunction(groupBitmap, UInt32)",
            "SimpleAggregateFunction(sum, Int64)",
            "Variant(String, Int64)",
        ],
    )
    def test_parameterised_types(self, registry: TypeRegistry, override: str):
        registry.validate_ch_override(override)

    def test_invalid_type(self, registry: TypeRegistry):
        with pytest.raises(InvalidChOverrideError):
            registry.validate_ch_override("NotAType")

    def test_invalid_type_message(self, registry: TypeRegistry):
        with pytest.raises(InvalidChOverrideError, match="not a supported ClickHouse type"):
            registry.validate_ch_override("Blob")


# ---------------------------------------------------------------------------
# Introspection
# ---------------------------------------------------------------------------


class TestIntrospection:
    def test_valid_primitives_for_use_case(self, registry: TypeRegistry):
        prims = registry.valid_primitives_for_use_case("dimension")
        assert "string" in prims
        assert "integer" in prims
        assert "text" not in prims

    def test_primitive_defaults(self, registry: TypeRegistry):
        defaults = registry.primitive_defaults("string")
        assert defaults["ch_type"] == "String"
        assert defaults["codec"] == "ZSTD(1)"
        assert defaults["nullable"] is True

    def test_primitive_defaults_unknown(self, registry: TypeRegistry):
        with pytest.raises(UnknownPrimitiveError):
            registry.primitive_defaults("nonexistent")


_DECLARED = {
    "primitives": {
        "string": {"ch_type": "String", "label": "Text line"},
        "decimalish": {"ch_type": "Float64"},
        "map": {"ch_type": "Map(String,String)"},
    },
    "use_cases": {
        "word_search": {
            "valid_primitives": ["string"],
            "label": "Word search",
            "description": "I search for whole words",
        },
        "similarity_search": {"valid_primitives": ["string"], "parameters": ["dims"]},
        "bloom": {"valid_primitives": ["string"]},
    },
    "cardinality": {
        "values": ["low", "high", "unknown"],
        "default": "unknown",
        "labels": {"low": "Few values"},
    },
    "attributes": {
        "lowcardinality": {"valid_primitives": ["string"]},
        "not_null": {"valid_primitives": "all", "label": "Not null"},
    },
    "ch_overrides": {
        "exact": ["Map(String,String)"],
        "options": [
            {"value": "Int8", "label": "Int8", "primitive": "string"},
            {
                "value": "Decimal",
                "label": "Decimal (fixed)",
                "primitive": "decimalish",
                "parameters": [
                    {"name": "precision", "kind": "integer"},
                    {"name": "scale", "label": "Scale places", "kind": "integer"},
                ],
                "template": "Decimal({precision},{scale})",
                "hint": "Fixed point.",
            },
        ],
    },
}


class TestVocabulary:
    def test_a_declared_label_wins_and_a_missing_one_reads_off_the_name(self):
        vocabulary = TypeRegistry(_DECLARED).vocabulary()

        assert {p.name: p.label for p in vocabulary.primitives} == {
            "string": "Text line",
            "decimalish": "Decimalish",
            "map": "Map",
        }
        use_cases = {u.name: u for u in vocabulary.use_cases}
        assert use_cases["word_search"].description == "I search for whole words"
        assert use_cases["similarity_search"].label == "Similarity search"
        assert use_cases["similarity_search"].parameters == ("dims",)

    def test_cardinality_carries_its_labels_default_and_the_retired_spelling(self):
        cardinality = TypeRegistry(_DECLARED).vocabulary().cardinality

        assert cardinality.values == ("low", "high", "unknown")
        assert cardinality.default == "unknown"
        assert cardinality.labels == {"low": "Few values", "high": "High", "unknown": "Unknown"}
        assert cardinality.retired_attributes == {"lowcardinality": "low"}

    def test_a_registry_that_declares_no_cardinality_gets_the_package_default(self):
        data = {k: v for k, v in _DECLARED.items() if k != "cardinality"}

        cardinality = TypeRegistry(data).vocabulary().cardinality

        assert (cardinality.values, cardinality.default) == (("low", "high", "unknown"), "unknown")

    def test_a_use_case_lists_the_names_it_replaced(self):
        use_cases = {u.name: u for u in TypeRegistry(_DECLARED).vocabulary().use_cases}

        assert use_cases["word_search"].retired_names == ("fulltext",)

    def test_the_retired_attribute_is_left_out_and_all_means_every_primitive(self):
        attributes = {a.name: a for a in TypeRegistry(_DECLARED).vocabulary().attributes}

        assert set(attributes) == {"not_null"}
        assert attributes["not_null"].valid_primitives == ("string", "decimalish", "map")

    def test_override_options_keep_their_template_and_hint(self):
        options = {o.value: o for o in TypeRegistry(_DECLARED).vocabulary().ch_override_options}

        assert options["Int8"].template is None
        assert options["Int8"].parameters == ()
        assert options["Decimal"].template == "Decimal({precision},{scale})"
        assert [(p.name, p.label, p.kind) for p in options["Decimal"].parameters] == [
            ("precision", "Precision", "integer"),
            ("scale", "Scale places", "integer"),
        ]
        assert options["Decimal"].hint == "Fixed point."

    @pytest.mark.parametrize(
        ("option", "message"),
        [
            ({"label": "No value", "primitive": "string"}, "with a 'value'"),
            ({"value": "Int8", "primitive": "nope"}, "primitive 'nope'"),
            ({"value": "Int8", "primitive": "string", "template": "Int8({n})"}, "or neither"),
            (
                {
                    "value": "Int8",
                    "primitive": "string",
                    "parameters": [{"name": "n", "kind": "integer"}],
                },
                "or neither",
            ),
            (
                {
                    "value": "Int8",
                    "primitive": "string",
                    "template": "Int8({n})",
                    "parameters": [{"name": "n", "kind": "float"}],
                },
                "kind of integer or text",
            ),
            (
                {
                    "value": "Int8",
                    "primitive": "string",
                    "template": "Int8()",
                    "parameters": [{"name": "n", "kind": "integer"}],
                },
                "does not use",
            ),
        ],
    )
    def test_a_malformed_override_option_is_refused(self, option, message):
        data = {**_DECLARED, "ch_overrides": {"options": [option]}}

        with pytest.raises(TypeRegistryError, match=message):
            TypeRegistry(data).vocabulary()

    def test_the_shipped_registry_offers_only_overrides_it_accepts(self, registry: TypeRegistry):
        options = registry.vocabulary().ch_override_options

        assert options
        for option in options:
            registry.validate_ch_override(
                (option.template or option.value).format(
                    **{parameter.name: 8 for parameter in option.parameters}
                )
            )

    def test_the_shipped_registry_describes_every_use_case(self, registry: TypeRegistry):
        assert all(entry.description for entry in registry.vocabulary().use_cases)

    def test_the_shipped_registry_labels_every_entry(self, registry: TypeRegistry):
        vocabulary = registry.vocabulary()

        assert len(vocabulary.primitives) == len(registry.primitives)
        assert all(
            entry.label
            for entry in (*vocabulary.primitives, *vocabulary.use_cases, *vocabulary.attributes)
        )
