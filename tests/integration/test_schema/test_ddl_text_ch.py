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


KEY = SchemaColumn.model_validate(
    {"name": "id", "type": "integer", "attribute": ["not_null"], "order": 0}
)


def _extra(field: str, value: str) -> SchemaColumn:
    kind = "integer" if "Delta" in value else "string"
    column = {"name": "extra", "type": kind, "attribute": ["not_null"], field: value}
    return SchemaColumn.model_validate(column)


def test_accepted_text_makes_its_column_and_refused_text_is_never_sent(
    manager_client, clickhouse_test_database
):
    db = clickhouse_test_database
    generator = DDLGenerator(TypeRegistry.default())
    config = DDLConfig(db=db)

    def create(table: str, *columns: SchemaColumn) -> None:
        manager_client.execute(generator.generate_create_table(table, list(columns), config))

    def add_to(table: str, column: SchemaColumn) -> None:
        manager_client.execute(generator.generate_alter_add_column(table, column, config))
        for statement in generator.generate_alter_add_indexes(table, column, config):
            manager_client.execute(statement)

    def changes_sent() -> int:
        manager_client.execute("SYSTEM FLUSH LOGS")
        return manager_client.query(
            "SELECT count() FROM system.query_log WHERE position(query, {db:String}) > 0"
            " AND query_kind IN ('Create', 'Alter', 'Delete', 'Drop')",
            parameters={"db": db},
        ).result_rows[0][0]

    for number, text in enumerate(ACCEPTED_TEXT.values()):
        create(f"made_{number}", KEY, _extra(*text))
        create(f"grown_{number}", KEY)
        add_to(f"grown_{number}", _extra(*text))
    with_extra = manager_client.query(
        "SELECT count() FROM system.columns WHERE database = {db:String} AND name = 'extra'",
        parameters={"db": db},
    ).result_rows
    assert with_extra == [(2 * len(ACCEPTED_TEXT),)]

    create("kept", KEY)
    manager_client.execute(f"INSERT INTO {db}.kept (id) VALUES (1)")
    before = changes_sent()
    assert before > 0
    for text in REFUSED_TEXT.values():
        with pytest.raises(DDLGenerationError):
            create("refused", KEY, _extra(*text))
        with pytest.raises(DDLGenerationError):
            add_to("kept", _extra(*text))

    assert changes_sent() == before
    assert manager_client.query(f"SELECT id FROM {db}.kept").result_rows == [(1,)]
