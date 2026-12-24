#  Project:      dfe-engine
#  File:         tests/integration/test_schema/test_ddl_text_ch.py
#  Purpose:      Accepted column text makes the table it says on real ClickHouse, refused text none
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The column text the engine splices into DDL, applied through ``execute`` as a deploy does."""

import pytest

from dfe_engine.schema.schema_ddl import DDLConfig, DDLGenerationError, DDLGenerator
from dfe_engine.source.models import SchemaColumn
from dfe_engine.source.type_registry import TypeRegistry
from tests.support.ddl_text import ACCEPTED_TEXT, REFUSED_TEXT

# The run's shared server is an older ClickHouse than the one deployed.
pytestmark = [pytest.mark.integration, pytest.mark.own_clickhouse]


def _columns(field: str, value: str) -> list[SchemaColumn]:
    kind = "integer" if "Delta" in value else "string"
    extra = {"name": "extra", "type": kind, "attribute": ["not_null"], field: value}
    key = {"name": "id", "type": "integer", "attribute": ["not_null"], "order": 0}
    return [SchemaColumn.model_validate(column) for column in (key, extra)]


def test_accepted_text_makes_its_table_and_refused_text_is_never_sent(
    manager_client, clickhouse_test_database
):
    generator = DDLGenerator(TypeRegistry.default())
    config = DDLConfig(db=clickhouse_test_database)

    def deploy(table: str, field: str, value: str) -> None:
        ddl = generator.generate_create_table(table, _columns(field, value), config)
        manager_client.execute(ddl)

    for number, text in enumerate(ACCEPTED_TEXT.values()):
        deploy(f"accepted_{number}", *text)
    for number, text in enumerate(REFUSED_TEXT.values()):
        with pytest.raises(DDLGenerationError):
            deploy(f"refused_{number}", *text)

    manager_client.command("SYSTEM FLUSH LOGS")
    sent = "SELECT count() FROM system.query_log WHERE query ILIKE {text:String}"
    counts = {
        table: manager_client.query(
            sent + " AND query_kind = 'Create'",
            parameters={"text": f"%{clickhouse_test_database}%{table}\\_%"},
        ).result_rows[0][0]
        for table in ("accepted", "refused")
    }
    assert counts["accepted"] >= len(ACCEPTED_TEXT)
    assert counts["refused"] == 0
    tables = manager_client.query(
        "SELECT count() FROM system.tables WHERE database = {db:String}",
        parameters={"db": clickhouse_test_database},
    ).result_rows
    assert tables[0][0] == len(ACCEPTED_TEXT)
