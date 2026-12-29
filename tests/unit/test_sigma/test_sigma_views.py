#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_sigma_views.py
#  Purpose:      A source's sigma view, stored on the source and built like any other
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A sigma view definition is the source's ``views`` entry.

Its ``_json`` fields render through the one view builder, and a rule reads the same
entry. The DDL is asserted as a string only (no live
ClickHouse).
"""

from dfe_engine.fieldmap.remap_view import build_source_view_ddl
from dfe_engine.fieldmap.resolver import view_mappings
from dfe_engine.source.models import Source
from tests.support.present import present

_MAPPINGS = {
    "EventID": {"json_path": "EventID", "type": "UInt32"},
    "CommandLine": {"column": "process_command_line", "json_path": "process.command_line"},
    "Image": "process_name",
}


def _source() -> Source:
    return Source.model_validate(
        {
            "source": "windows-audit",
            "match": {"field": "tags.collector.type", "value": "windows-audit"},
            "views": [{"standard": "sigma", "taxonomy": "windows", "custom_mappings": _MAPPINGS}],
        }
    )


def test_a_stored_definition_reads_json_paths_and_columns():
    source = _source()
    mappings = view_mappings(present(source.view_for("sigma")), "sigma", source.source, None)

    ddl = present(
        build_source_view_ddl(
            "sigma", source.table_name, mappings, ["_json", "process_name"], db="default"
        )
    )

    assert "CREATE OR REPLACE VIEW `default`.`windows-audit_sigma` AS" in ddl
    assert "toUInt32OrNull(toString(_json.`EventID`)) AS `EventID`" in ddl
    # The table has no process_command_line column, so the field reads from _json.
    assert "CAST(_json.`process.command_line` AS Nullable(String)) AS `CommandLine`" in ddl
    assert "`process_name` AS `Image`" in ddl
    assert ddl.rstrip().endswith("FROM `default`.`windows-audit`;")


def test_the_stored_definition_survives_the_source_document():
    stored = Source.model_validate(_source().to_yaml_dict())

    view = present(stored.view_for("sigma"))
    assert view.custom_mappings == present(_source().view_for("sigma")).custom_mappings
    assert view.include_source_columns is True
    assert "include_source_columns" not in str(_source().to_yaml_dict())
