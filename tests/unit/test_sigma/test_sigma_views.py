#  Project:      dfe-engine
#  File:         tests/unit/test_sigma/test_sigma_views.py
#  Purpose:      A source's sigma view, stored on the source and built like any other
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A sigma view definition is the source's ``views`` entry.

Its ``_json`` fields render through the one view builder, and the Sigma source
mapper reads the same entry. The DDL is asserted as a string only (no live
ClickHouse).
"""

from collections.abc import Collection

from dfe_engine.fieldmap.remap_view import build_source_view_ddl
from dfe_engine.ingest.models import IngestRules
from dfe_engine.sigma.source_mapper import SigmaSourceMapper
from dfe_engine.source.models import Source
from dfe_engine.source.registry import SourceNotFoundError
from tests.support.present import present

_MAPPINGS = {
    "EventID": {"json_path": "EventID", "type": "UInt32"},
    "CommandLine": {"column": "process_command_line", "json_path": "process.command_line"},
    "Image": "process_name",
}


class _FakeSourceRegistry:
    def __init__(self, sources: list[Source]) -> None:
        self._sources = {s.source: s for s in sources}

    def get_source(self, name: str) -> Source:
        if name not in self._sources:
            raise SourceNotFoundError(f"Source '{name}' not found")
        return self._sources[name]

    def get_all_sources(
        self, enabled_only: bool = False, *, states: Collection[str] | None = None
    ) -> list[Source]:
        return list(self._sources.values())

    def ingest_rules(self) -> IngestRules:
        return IngestRules()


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
    mappings = SigmaSourceMapper(_FakeSourceRegistry([source])).get_field_mappings("windows-audit")

    ddl = present(
        build_source_view_ddl(
            "sigma", source.table_name, mappings, ["_json", "process_name"], db="default"
        )
    )

    assert "CREATE OR REPLACE VIEW `default`.`windows-audit_sigma` AS" in ddl
    assert "toUInt32OrNull(toString(assumeNotNull(_json).`EventID`)) AS `EventID`" in ddl
    # The table has no process_command_line column, so the field reads from _json.
    assert (
        "CAST(assumeNotNull(_json).`process.command_line` AS Nullable(String)) AS `CommandLine`"
        in ddl
    )
    assert "`process_name` AS `Image`" in ddl
    assert ddl.rstrip().endswith("FROM `default`.`windows-audit`;")


def test_the_stored_definition_survives_the_source_document():
    stored = Source.model_validate(_source().to_yaml_dict())

    view = present(stored.view_for("sigma"))
    assert view.custom_mappings == present(_source().view_for("sigma")).custom_mappings
    assert view.include_source_columns is True
    assert "include_source_columns" not in str(_source().to_yaml_dict())
