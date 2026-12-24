#  Project:      dfe-engine
#  File:         tests/unit/test_api/test_ddl_text.py
#  Purpose:      The API refuses schema and engine text that is more than one codec, type or engine
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Nothing refused is written, so no later deploy can read it back."""

from pathlib import Path

import pytest

from dfe_engine.source.type_registry import MAX_COLUMN_TEXT_LENGTH
from dfe_engine.yaml_utils import yaml_dump
from tests.support.ddl_text import REFUSED_TEXT

SCHEMAS = "/api/v1/schemas"

# A schema write takes no ``index``: the API's column model has no such field.
WRITABLE = {name: text for name, text in REFUSED_TEXT.items() if text[0] != "index"}

REFUSED_ENGINES = {
    "a second statement": "ReplacingMergeTree(seen; SELECT 1)",
    "a second clause": "ReplacingMergeTree(seen) ORDER BY tuple()",
    "a comment": "ReplacingMergeTree(seen -- )",
    "an expression": "ReplacingMergeTree(seen + 1)",
    "an open bracket": "ReplacingMergeTree(seen",
    "a string": "ReplacingMergeTree('/tables/a', 'one')",
}


def _version(field: str, value: str) -> dict:
    column = {"name": "extra", "type": "string", "_field_type": "base", field: value}
    return {"date": "2026-01-01", "type": "model", "summary": "probe", "columns": [column]}


def _write_everywhere(client, headers, field: str, value: str) -> dict:
    """Each schema route's answer to one column's text."""
    bad = {"current": "1.0.0", "versions": {"1.0.0": _version(field, value)}}
    good = {"current": "1.0.0", "versions": {"1.0.0": _version("codec", "ZSTD(1)")}}
    kept = client.post(f"{SCHEMAS}/definitions/meta/kept", json=good, headers=headers)
    assert kept.status_code == 201, kept.text
    return {
        "create": client.post(f"{SCHEMAS}/definitions/meta/probe", json=bad, headers=headers),
        "add version": client.post(
            f"{SCHEMAS}/definitions/meta/kept/versions",
            json={"type": "addition", "columns": bad["versions"]["1.0.0"]["columns"]},
            headers=headers,
        ),
        "import": client.post(
            f"{SCHEMAS}/import", json={"path": "meta/probe", **bad}, headers=headers
        ),
    }


@pytest.mark.parametrize("name", WRITABLE)
def test_no_schema_route_writes_refused_text(client, admin_headers, name):
    field, value = WRITABLE[name]

    answers = _write_everywhere(client, admin_headers, field, value)

    assert {way: answer.status_code for way, answer in answers.items()} == dict.fromkeys(
        answers, 422
    )
    for answer in answers.values():
        assert f"The {field} for column 'extra' " in answer.json()["detail"]
    listed = client.get(SCHEMAS, headers=admin_headers).text
    assert "meta/kept" in listed
    assert "meta/probe" not in listed


@pytest.mark.parametrize("field", ["default", "codec", "ch_override", "comment", "expr"])
def test_no_schema_route_takes_text_over_the_longest(client, admin_headers, field):
    too_long = "x" * (MAX_COLUMN_TEXT_LENGTH + 1)

    answers = _write_everywhere(client, admin_headers, field, too_long)

    assert {way: answer.status_code for way, answer in answers.items()} == dict.fromkeys(
        answers, 422
    )
    for answer in answers.values():
        assert f"at most {MAX_COLUMN_TEXT_LENGTH} characters" in answer.text


@pytest.mark.parametrize("engine", REFUSED_ENGINES.values(), ids=list(REFUSED_ENGINES))
def test_no_source_is_written_with_a_refused_engine(client, admin_headers, sample_source, engine):
    body = {**sample_source, "schema_config": {"engine": engine}}

    answer = client.post("/api/v1/sources", json=body, headers=admin_headers)

    assert answer.status_code == 422, answer.text
    listed = client.get(f"/api/v1/sources/{sample_source['source']}", headers=admin_headers)
    assert listed.status_code == 404


@pytest.mark.parametrize("route", ["build", "deploy"])
def test_a_schema_file_edited_by_hand_is_refused_as_the_callers_fault(
    client, admin_headers, sample_source, api_settings, route
):
    column = {"name": "extra", "type": "string", "codec": "ZSTD(1); SELECT 1"}
    schemas = Path(api_settings.schemas.schemas_dir)
    (schemas / "meta").mkdir(parents=True, exist_ok=True)
    versions = {"1.0.0": {"columns": [column]}}
    yaml_dump({"current": "1.0.0", "versions": versions}, schemas / "meta" / "edited.yaml")
    body = {**sample_source, "schema_config": {"meta_schema": "meta/edited"}}
    created = client.post("/api/v1/sources", json=body, headers=admin_headers)
    assert created.status_code == 201, created.text

    answer = client.post(
        f"/api/v1/sources/{sample_source['source']}/{route}", json={}, headers=admin_headers
    )

    assert answer.status_code == 400, answer.text
    assert "The codec for column 'extra' " in answer.json()["detail"]
