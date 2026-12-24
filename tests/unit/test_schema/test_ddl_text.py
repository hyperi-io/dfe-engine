#  Project:      dfe-engine
#  File:         tests/unit/test_schema/test_ddl_text.py
#  Purpose:      Column text that is more than one codec, index or type never becomes DDL
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Each refused value against each way a column reaches DDL.

The API routes are in ``tests/unit/test_api/test_ddl_text.py``, and ClickHouse's own
answer in ``tests/integration/test_schema/test_ddl_text_ch.py``.
"""

from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from dfe_engine.api.v1.system import SystemDefaultsPatch
from dfe_engine.fieldmap.remap_view import RemapColumn
from dfe_engine.schema.schema_builder_v2 import SchemaBuildError, SchemaBuilderV2
from dfe_engine.schema.schema_ddl import DDLGenerationError, DDLGenerator
from dfe_engine.schema.schema_manager import SchemaVersionError, add_version_in
from dfe_engine.sigma.views import SigmaViewColumn
from dfe_engine.source.models import SchemaColumn, Source, SourceSchema
from dfe_engine.source.type_registry import MAX_COLUMN_TEXT_LENGTH, TypeRegistry
from dfe_engine.yaml_utils import yaml_dump
from tests.support.ddl_text import ACCEPTED_TEXT, REFUSED_TEXT


def _source(**schema: str) -> Source:
    return Source.model_validate(
        {
            "source": "probe",
            "display_name": "Probe",
            "match": {"field": "tags.collector.type", "value": "probe"},
            "header": {"type": "minimal"},
            "schema": schema,
        }
    )


def _create_table(column: dict, _: Path) -> str:
    generator = DDLGenerator(TypeRegistry.default())
    return generator.generate_create_table("probe", [SchemaColumn.model_validate(column)])


def _add_column(column: dict, _: Path) -> str:
    generator = DDLGenerator(TypeRegistry.default())
    model = SchemaColumn.model_validate(column)
    added = generator.generate_alter_add_column("probe", model)
    return added + "".join(generator.generate_alter_add_indexes("probe", model))


def _schema_version(column: dict, _: Path) -> str:
    document: dict = {}
    add_version_in(document, "1.0.0", [column], origin="probe")
    return str(document)


def _file_in_the_deploy_repo(column: dict, root: Path) -> str:
    (root / "meta").mkdir()
    versions = {"1.0.0": {"columns": [column]}}
    yaml_dump({"current": "1.0.0", "versions": versions}, root / "meta" / "probe.yaml")
    builder = SchemaBuilderV2(schemas_base_dir=root)
    return builder.build(_source(meta_schema="meta/probe")).create_table_ddl


def _additional_fields_file(column: dict, root: Path) -> str:
    yaml_dump({"columns": [column]}, root / "extra.yaml")
    builder = SchemaBuilderV2(schemas_base_dir=root)
    return builder.build(_source(additional_fields="extra.yaml")).create_table_ddl


WAYS_IN = {
    "create table": (_create_table, DDLGenerationError),
    "add column": (_add_column, DDLGenerationError),
    "schema version": (_schema_version, SchemaVersionError),
    "schema file": (_file_in_the_deploy_repo, SchemaBuildError),
    "additional fields file": (_additional_fields_file, SchemaBuildError),
}


def _column(field: str, value: str) -> dict:
    return {"name": "extra", "type": "string", field: value}


@pytest.mark.parametrize("way", WAYS_IN)
@pytest.mark.parametrize("name", REFUSED_TEXT)
def test_refused_text_names_its_column_and_field(tmp_path: Path, way: str, name: str):
    field, value = REFUSED_TEXT[name]
    render, error = WAYS_IN[way]

    with pytest.raises(error, match=f"The {field} for column 'extra' "):
        render(_column(field, value), tmp_path)


@pytest.mark.parametrize("field", ["default", "codec", "index", "ch_override", "comment", "expr"])
def test_a_schema_file_holding_text_over_the_longest_does_not_build(tmp_path: Path, field: str):
    longest = "x" * MAX_COLUMN_TEXT_LENGTH
    SchemaColumn.model_validate(_column(field, longest))

    with pytest.raises(SchemaBuildError, match=f"at most {MAX_COLUMN_TEXT_LENGTH} characters"):
        _file_in_the_deploy_repo(_column(field, f"{longest}x"), tmp_path)


@pytest.mark.parametrize(
    ("model", "body", "field"),
    [
        (SourceSchema, {}, "engine"),
        (SystemDefaultsPatch, {}, "engine"),
        (RemapColumn, {"field": "f", "source_column": "c"}, "type"),
        (SigmaViewColumn, {"sigma_field": "f", "source_column": "c"}, "type"),
    ],
)
def test_text_over_the_longest_is_refused_before_it_is_read(
    model: type[BaseModel], body: dict[str, str], field: str
):
    text = "MergeTree" + "x" * MAX_COLUMN_TEXT_LENGTH

    with pytest.raises(ValidationError) as refused:
        model.model_validate({**body, field: text})

    assert [(e["loc"], e["type"]) for e in refused.value.errors()] == [
        ((field,), "string_too_long")
    ]


@pytest.mark.parametrize("way", WAYS_IN)
@pytest.mark.parametrize("name", ACCEPTED_TEXT)
def test_accepted_text_renders_as_written(tmp_path: Path, way: str, name: str):
    field, value = ACCEPTED_TEXT[name]
    render, _ = WAYS_IN[way]

    rendered = render(_column(field, value), tmp_path)

    assert way == "schema version" or value in rendered
