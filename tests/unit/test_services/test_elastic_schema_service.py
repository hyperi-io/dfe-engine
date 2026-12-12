#  Project:      dfe-engine
#  File:         tests/unit/test_services/test_elastic_schema_service.py
#  Purpose:      Tests for Elasticsearch template -> meta-schema conversion
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

import json

import pytest

from dfe_engine.services.schema.elastic_schema_service import (
    CARDINALITY_NOT_MEASURED,
    ElasticSchemaConversionError,
    ElasticSchemaService,
)
from tests.support.present import present

MINIMAL_BEAT_TEMPLATE = {
    "template": {
        "mappings": {
            "properties": {
                "container": {
                    "properties": {
                        "name": {"ignore_above": 1024, "type": "keyword"},
                        "labels": {"type": "object"},
                    }
                },
                "@timestamp": {"type": "date"},
                "message": {
                    "type": "text",
                    "fields": {"keyword": {"type": "keyword", "ignore_above": 1024}},
                },
                "event": {
                    "properties": {"dataset": {"type": "keyword"}},
                },
            }
        }
    }
}


def test_template_dict_to_columns_keyword_nested_and_timestamp_name() -> None:
    cols = ElasticSchemaService.template_dict_to_columns(MINIMAL_BEAT_TEMPLATE)
    by_name = {c.name: c for c in cols}

    assert by_name["container_name"].type == "string"
    assert by_name["container_name"].expr == "@source: container.name"
    # A template does not carry cardinality, so a plain keyword gets neither.
    assert by_name["container_name"].attribute is None
    assert by_name["container_name"].use_case is None

    assert by_name["timestamp"].expr == "@source: @timestamp"

    assert by_name["message"].type == "text"
    assert by_name["message_keyword"].expr == "@source: message.keyword"

    assert by_name["event_dataset"].type == "string"


def test_empty_object_emits_json_column() -> None:
    cols = ElasticSchemaService.template_dict_to_columns(MINIMAL_BEAT_TEMPLATE)
    labels = next(c for c in cols if c.name == "container_labels")
    assert labels.type == "json"
    assert labels.expr == "@source: container.labels"


def test_template_json_to_columns_from_json_string() -> None:
    raw = json.dumps(MINIMAL_BEAT_TEMPLATE)
    cols = ElasticSchemaService.template_json_to_columns(raw)
    assert len(cols) >= 5
    names = {c.name for c in cols}
    assert "container_name" in names
    assert "timestamp" in names


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("not json {{{", id="malformed"),
        pytest.param(b'{"mappings": "\xff\xfe"}', id="not-utf8"),
    ],
)
def test_invalid_json_raises(raw) -> None:
    with pytest.raises(ElasticSchemaConversionError, match="Invalid JSON"):
        ElasticSchemaService.template_json_to_columns(raw)


def _nested_properties(depth: int) -> str:
    return (
        '{"mappings":' + '{"properties":{"a":' * depth + '{"type":"keyword"}' + "}}" * depth + "}"
    )


@pytest.mark.parametrize("depth", [5_000, 200_000], ids=["past-the-walk", "past-the-parser"])
def test_a_mapping_nested_past_the_stack_is_a_conversion_error(depth) -> None:
    # Which of the JSON parser and the walk runs out first depends on the host's stack size.
    with pytest.raises(ElasticSchemaConversionError, match="nested too deeply"):
        ElasticSchemaService.template_json_to_columns(_nested_properties(depth))


def test_missing_mappings_raises() -> None:
    with pytest.raises(ElasticSchemaConversionError, match="Expected"):
        ElasticSchemaService.template_dict_to_columns({"foo": 1})


def test_top_level_mappings_shape() -> None:
    doc = {"mappings": {"properties": {"pid": {"type": "long"}}}}
    cols = ElasticSchemaService.template_dict_to_columns(doc)
    by_name = {c.name: c for c in cols}
    assert by_name["pid"].type == "integer"


def test_mappings_properties_missing_raises() -> None:
    with pytest.raises(ElasticSchemaConversionError, match=r"mappings\.properties"):
        ElasticSchemaService.template_dict_to_columns({"mappings": {}})
    with pytest.raises(ElasticSchemaConversionError, match=r"mappings\.properties"):
        ElasticSchemaService.template_dict_to_columns({"mappings": {"properties": []}})


def test_subtree_selection_imports_only_named_roots() -> None:
    """roots=[...] imports just the JSON-root scalars + subtrees you name (per-module
    beats import: common + ECS + the module subtree, not the whole template)."""
    # Only the '@timestamp' root scalar + the 'event' subtree - drop container + message.
    cols = ElasticSchemaService.template_dict_to_columns(
        MINIMAL_BEAT_TEMPLATE, roots=["@timestamp", "event"]
    )
    names = {c.name for c in cols}
    assert names == {"timestamp", "event_dataset"}
    assert "container_name" not in names
    assert "message" not in names


def test_subtree_selection_none_imports_everything() -> None:
    """roots=None is back-compat: import the whole template."""
    full = {c.name for c in ElasticSchemaService.template_dict_to_columns(MINIMAL_BEAT_TEMPLATE)}
    assert {"container_name", "timestamp", "message", "event_dataset"} <= full


def test_document_root_not_object_raises() -> None:
    with pytest.raises(ElasticSchemaConversionError, match="Document root"):
        ElasticSchemaService.template_dict_to_columns([])  # ty: ignore[invalid-argument-type]  # the refused root is the point of the test


def test_template_json_dict_and_bytes_paths() -> None:
    cols_dict = ElasticSchemaService.template_json_to_columns(MINIMAL_BEAT_TEMPLATE)
    raw = json.dumps(MINIMAL_BEAT_TEMPLATE).encode("utf-8")
    cols_bytes = ElasticSchemaService.template_json_to_columns(raw)
    assert {c.name for c in cols_dict} == {c.name for c in cols_bytes}


def test_template_json_non_object_root_raises() -> None:
    with pytest.raises(ElasticSchemaConversionError, match="JSON root must be an object"):
        ElasticSchemaService.template_json_to_columns("[1]")


def test_es_type_mapping_variants() -> None:
    doc = {
        "mappings": {
            "properties": {
                "wc": {"type": "wildcard"},
                "ck": {"type": "constant_keyword"},
                "ver": {"type": "version"},
                "mot": {"type": "match_only_text"},
                "sh": {"type": "short"},
                "by": {"type": "byte"},
                "ul": {"type": "unsigned_long"},
                "hf": {"type": "half_float"},
                "sf": {"type": "scaled_float"},
                "dn": {"type": "date_nanos"},
                "ipf": {"type": "ip"},
                "gp": {"type": "geo_point"},
                "gs": {"type": "geo_shape"},
                "flat": {"type": "flattened"},
                "bin": {"type": "binary"},
                "rf": {"type": "rank_feature"},
                "rfs": {"type": "rank_features"},
                "weird": {"type": "unknown_es_type"},
                "boolf": {"type": "boolean"},
                "dbl": {"type": "double"},
            }
        }
    }
    cols = ElasticSchemaService.template_dict_to_columns(doc)
    by_name = {c.name: c for c in cols}

    assert by_name["wc"].type == "string"
    assert by_name["mot"].type == "text"
    assert by_name["sh"].type == "integer"
    assert by_name["hf"].type == "float"
    assert by_name["boolf"].type == "boolean"
    assert by_name["ipf"].type == "ip"
    assert by_name["gp"].type == "geo_point"
    for json_name in ("gs", "flat", "bin", "rf", "rfs", "weird"):
        assert by_name[json_name].type == "json"
    assert by_name["dn"].type == "datetime"


def test_alias_field_skipped() -> None:
    doc = {
        "mappings": {
            "properties": {
                "real": {"type": "keyword"},
                "alias_field": {"type": "alias", "path": "real"},
            }
        }
    }
    cols = ElasticSchemaService.template_dict_to_columns(doc)
    assert {c.name for c in cols} == {"real"}


def test_non_dict_property_value_skipped() -> None:
    doc = {"mappings": {"properties": {"broken": "not-a-mapping"}}}
    cols = ElasticSchemaService.template_dict_to_columns(doc)
    assert cols == []


def test_implicit_object_numeric_type_descends() -> None:
    doc = {
        "mappings": {
            "properties": {
                "outer": {"type": 1, "properties": {"inner": {"type": "keyword"}}}  # type: ignore[dict-item]
            }
        }
    }
    cols = ElasticSchemaService.template_dict_to_columns(doc)
    by_name = {c.name: c for c in cols}
    assert by_name["outer_inner"].type == "string"


def test_malformed_leaf_with_properties_descends() -> None:
    doc = {
        "mappings": {
            "properties": {
                "odd": {
                    "type": "keyword",
                    "properties": {"nested_kw": {"type": "keyword"}},
                }
            }
        }
    }
    cols = ElasticSchemaService.template_dict_to_columns(doc)
    by_name = {c.name: c for c in cols}
    # Keyword + nested properties is treated as container-only. Children are emitted.
    assert "odd" not in by_name
    assert by_name["odd_nested_kw"].type == "string"


def test_declared_use_cases_are_set_and_guessed_ones_are_not() -> None:
    """Only the intent the template states: text searches words, numerics and dates
    range, a constant_keyword is one value. A plain keyword says nothing."""
    doc = {
        "mappings": {
            "properties": {
                "url_full": {"type": "keyword", "ignore_above": 1024},
                "wc": {"type": "wildcard"},
                "ver": {"type": "version"},
                "ck": {"type": "constant_keyword"},
                "msg": {"type": "text"},
                "count": {"type": "long"},
                "when": {"type": "date"},
                "flag": {"type": "boolean"},
                "addr": {"type": "ip"},
            }
        }
    }
    by_name = {c.name: c for c in ElasticSchemaService.template_dict_to_columns(doc)}

    for undecided in ("url_full", "wc", "ver"):
        assert by_name[undecided].use_case is None
        assert by_name[undecided].attribute is None
        # Blank because nobody measured, not because it was judged to need no index.
        assert CARDINALITY_NOT_MEASURED in present(by_name[undecided].comment)

    for decided in ("ck", "msg", "count", "when", "flag", "addr"):
        assert CARDINALITY_NOT_MEASURED not in present(by_name[decided].comment)

    assert by_name["ck"].use_case == "dimension"
    assert by_name["ck"].cardinality == "low"
    assert by_name["ck"].attribute is None
    assert by_name["msg"].use_case == "word_search"
    assert by_name["count"].use_case == "range"
    assert by_name["when"].use_case == "range"
    assert by_name["flag"].use_case == "dimension"
    # An IP is asked for ranges and CIDR scans, never grouped by as a dimension.
    assert by_name["addr"].use_case == "range"


def test_index_false_drops_the_index_and_keeps_the_column() -> None:
    """ECS marks event.original `index: false, doc_values: false` - the template
    saying it is stored but never searched or grouped by."""
    doc = {
        "mappings": {
            "properties": {
                "event": {
                    "properties": {
                        "original": {
                            "type": "keyword",
                            "index": False,
                            "doc_values": False,
                        },
                        "kind": {"type": "constant_keyword"},
                        "seq": {"type": "long", "index": False},
                    }
                }
            }
        }
    }
    by_name = {c.name: c for c in ElasticSchemaService.template_dict_to_columns(doc)}

    assert by_name["event_original"].type == "string"
    assert by_name["event_original"].use_case is None
    assert by_name["event_original"].attribute is None
    # The template answered the question, so the column is decided, not unmeasured.
    assert CARDINALITY_NOT_MEASURED not in present(by_name["event_original"].comment)
    # Suppression beats the type default, including where the type is bounded.
    assert by_name["event_seq"].use_case is None
    assert by_name["event_kind"].use_case == "dimension"


def test_schema_subpackage_reexports() -> None:
    import dfe_engine.services.schema as schema_pkg

    assert schema_pkg.ElasticSchemaService is ElasticSchemaService
    assert schema_pkg.ElasticSchemaConversionError is ElasticSchemaConversionError
